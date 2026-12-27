import base64
import copy
import io
import re
import uuid
from urllib.parse import quote, urlencode, urljoin, urlsplit

import werkzeug.exceptions
from flask import request, current_app, abort, jsonify, json, g, url_for, redirect, make_response, flash
from flask_babel import _
from flask_login import current_user
from furl import furl
# D1433, as D1432 in app/community/util.py: SQLAlchemy raises
# `sqlalchemy.exc.IntegrityError`, which has no psycopg2 ancestor, so the
# `except IntegrityError` around the Accept handler's CommunityMember insert never
# fired. Two Accepts for one join request -- a retry, or a peer sending both an
# Accept and an Announce of it -- lost the race on the unique constraint and took
# the whole inbox request down with a 500 instead of logging the membership as
# already existing.
from sqlalchemy.exc import IntegrityError
from sqlalchemy import and_, desc, exists, not_, or_, text, func, select, union_all, literal_column

import app.community.subscribe as community_subscribe
from app.extensions import db, cache, celery, limiter
from app.atproto import actors as atproto_actors
from app.activitypub import bp
from app.activitypub import c2s
from app.oauth_server.protect import require_oauth
from app.onion import KEEP, apply_audit, audit_field, is_onion_request
from app.project_links import project_links
from app.onion_store import onion_store_optional
from app.activitypub.actor_lookup import find_actor_by_url
from app.activitypub import featured_collections
from app.activitypub import c2s_feeds, c2s_media, c2s_mutes, c2s_proxy, reader_media
from app.activitypub.featured_collections import FEATURED_CONTEXT_TERMS
from app.activitypub.person import c2s_terms, comments_url, communities_url, community_posts_url, \
    person_comments_url, person_posts_url, \
    MUTES_TERMS, mutes_url, blocked_url, bookmarks_url, conversation_url, conversations_url, directory_url, search_url, tag_posts_url, \
    notifications_url, notification_url, person_document, timeline_url, tube_url, feeds_url, feed_directory_url, \
    feed_posts_url, topics_url, topic_posts_url
from app.activitypub.entitlement import PRIVATE_HEADERS, actor_document, addressees_of, audience_entitles, bearer_read_refused, signed_requester_actor, \
    without_blind_addressing
from app.activitypub.signature import POST_REQUIRED, HttpSignature, publish_async_posts, signed_at, VerificationError, VerificationFormatError, default_context, LDSignature, \
    send_post_request, verify_with_key_refresh, request_key_id
from app.activitypub.custom_emoji import learn_emoji, remote_emoji
from app.activitypub.util import learn_relayed_reaction_emoji
from app.activitypub.dedupe import resolve_undone
from app.mastodon.chats import member_conversation
from app.mastodon.ids import status_id
from app.activitypub.util import _activitypub_response, _local_blocklist_or_404, active_half_year, active_month, \
    ACTOR_UPDATE_TYPES, ANNOUNCED_DELETE_DEFERRED, ANNOUNCED_GROUP_DELETE_REFUSED, ban_user, \
    comment_count_collections, comment_model_to_json, community_actor_data, community_ban_remove_data, \
    community_members, create_activity_of, create_post, create_post_reply, cross_origin_delete_delay, current_as_sent, \
    current_ld_signed, delete_post_or_comment, delete_remote_group, ensure_domains_match, find_actor_or_create, \
    find_actor_or_create_cached, find_community, find_liked_object, find_microblogging_community, \
    find_reported_object, GROUP_DELETED_MESSAGE, held_vote_direction, is_activitypub_request, is_vote, \
    LD_SIGNED_LOG_PREFIX, local_comments, local_posts, log_incoming_ap, may_delete_group, object_has_missing_fields, \
    parse_ban_expiry, post_replies_for_ap, post_to_activity, post_to_page, proactively_delete_content, \
    process_announce_of_uri, process_quote_boost, process_report, refresh_community_profile, \
    refresh_community_profile_task, refresh_user_profile_task, resolve_remote_post_from_search, \
    restore_post_or_comment, site_ban_remove_data, unban_user, undo_boost, undo_reaction, undo_vote, \
    update_post_from_activity, update_post_reply_from_activity, user_followers_count, user_following_count, \
    user_liked_count, users_total, verify_announced_inner, verify_ld_accepted_activity, verify_object_from_source, \
    vote_state, withdraw_flag
from app.activitypub.content_fields import MEDIA_OBJECT_TYPES, media_url_from, MEDIA_URL_KIND, NEW_CONTENT_TYPES
from app.activitypub.addressing import announce_target_uri
from app.activitypub.type_names import NO_STRING_TYPE_MESSAGE, normalise_activity_types
from app.activitypub.inboxes import follow_answer_inbox
from app.activitypub.dedupe import activity_accepted_key, activity_dedupe_key, claim_activity, current_signed_at, \
    DEFERRABLE_TYPES, deferred_count_key, DEFERRED_HEADERS, deferred_key, DEFERRED_MAX_BYTES, DEFERRED_PER_HOST, \
    DEFERRED_SECONDS, FOLLOW_TYPES, mark_accepted, PARKED_RERUN_ENVIRON, release_activity, release_undone_activity, \
    VOTE_TYPES
from app.activitypub.ids import _id_of, comparable_authority, names_actor
from app.activitypub.objects import post_count_collections
from app.activitypub.fetch import remote_object_to_json
# The module, not the name: app.community.routes reaches this file through
# app.activitypub.signature before show_community is defined (U-circular-import)
import app.chat.util as chat_util
from app.chat import membership
import app.community.live as community_live
import app.microblog_feed as microblog_feed
import app.profile_privacy as profile_privacy
import app.community.routes as community_routes
import app.fediverse_preview as fediverse_preview
import app.plain_names as plain_names
# The module, not the name, as app.community.routes above: safe whichever of the two is imported first
import app.blocklist.routes as blocklist_routes
from app.community.util import send_to_remote_instance, send_to_remote_instance_fast
from app.discovery import SYNC_ACCEPTED, SYNC_REJECTED
from app.discovery.instance_answers import instance_actor_answer, record_answer
from app.relays import current_relay_id
from app.relays import inbound as relay_inbound
from app.local_only import community_local_only, federated_mentions, federating_clause, hidden_here_clause, \
    refused_outbound, user_local_only, without_hidden_here
from app.local_names import actor_handle, local_clause, split_local_name
import app.client_identity as client_identity
from app.mastodon import instance as mastodon_instance
from app.mastodon.pixelfed_config import pixelfed_configuration
from app.federation_urls import activity_id, community_collection_id, domain_site_name, federating_storefront, instance_actor_url, \
    is_federating_url, object_base, owned_elsewhere, owner_base, owner_domain
from app.storefront import acting_for, current_storefront, primary_domain, domain_authority, domain_base_url, \
    domain_for_host, federating_base, hosted_instance_ids, is_served_name, nodeinfo_open_registrations, registration_mode_on, \
    storefront_cache_key
from app.discovery.podcast import PODCAST_DROP, podcast_person_follow_target, podcast_route_for, podcast_twin_user
from app.constants import *
# The module, not the name: app.feed.routes reaches this file through
# app.activitypub before show_feed is defined (import cycle: feed.routes)
import app.feed.routes as feed_routes
from app.feed.util import actor_to_feed
from app.feed_domains import federating_feed_clause, feed_local_only
from app.mastodon.kinds import KINDS as NOTIFICATION_KIND_NAMES
from app.models import User, Community, CommunityJoinRequest, CommunityMember, ActivityPubLog, Post, \
    PostReply, Instance, AllowedInstances, BannedInstances, utcnow, Site, Notification, \
    ChatMessage, Conversation, UserFollower, UserBlock, Poll, PollChoice, Feed, FeedItem, FeedMember, FeedJoinRequest, \
    IpBan, ActivityBatch, InstanceBan, UserFollowRequest, votes_cast_today, QuoteAuthorization, \
    Blocklist, BlocklistItem, BlocklistMember, BlocklistJoinRequest, blocklist_base
# The module, not the names: app.post.routes reaches this file through
# app.activitypub.signature before they are defined (import cycle: post.routes)
import app.post.routes as post_routes
from app.visibility import OPEN_VISIBILITIES, followers_only_addressing, is_open, listable_clause, post_title_for, \
    post_withheld_from_peers, visible_to_clause
from app.shared.tasks import task_selector
import app.shared.user as shared_user   # the module: app.shared.user reaches this one through app.user (cycle)
# The module, not the names: app.shared.tasks.pages reaches this file through
# app.activitypub.signature before they are defined (import cycle: shared.tasks.pages)
import app.shared.tasks.pages as shared_pages
import app.shared.feed as shared_feed   # the module, as app.reads.posts imports it
# The module, not the name: app.user.routes reaches this file through
# app.activitypub.signature before show_profile is defined (import cycle: user.routes)
import app.user.routes as user_routes
from app.user.utils import search_for_user
from app.email_address import normalised_ip
from app.bearer import bearer_credentials
from app.utils import banned_ip_addresses, user_banned_from_community, gibberish, get_setting, community_membership, \
    ap_datetime, ip_address, can_downvote, can_upvote, can_create_post, awaken_dormant_instance, shorten_string, \
    can_create_post_reply, sha256_digest, community_moderators, html_to_text, add_to_modlog, instance_banned, \
    get_redis_connection, feed_membership, feed_readable_by, get_task_session, patch_db_session, blocked_phrases, \
    orjson_response, moderating_communities, joined_communities, moderating_communities_ids, \
    moderating_communities_ids_all_users, publish_sse_event, blocked_users, block_honey_pot, instance_allowed, \
    requestor_domain, markdown_to_html, allowlist_html, blocklist_membership, activity_is_type, admin_required, \
    login_required
from app.media_ranges import accepted_media_ranges
from app.url_checks import url_host
from app.capped_fetch import FETCH_MAX_BYTES
from app.permissions import user_access
import urllib.parse
import app.extensions as app_pkg
import app.shared.blocklist as shared_blocklist   # the module: it reaches this one through app.activitypub
from app.profiles import pinnable, pins_of

# D160/D180/D195 (owner ruling): one Cache-Control policy for every ActivityPub document served here, by kind.
# A miss (404 or 410) is never cached, so a peer asking before an object exists does not keep the answer.
AP_CACHE_ACTOR = 'public, max-age=300'
AP_CACHE_CONTENT = 'public, max-age=120'
AP_CACHE_COLLECTION = 'public, max-age=60'
AP_CACHE_MISS = 'no-store'

# D173 (owner ruling): an outbox is an OrderedCollection naming its pages, each ?page=N an OrderedCollectionPage
OUTBOX_PAGE_SIZE = 50

POSTGRES_INTEGER_MAX = 2 ** 31 - 1   # an integer primary key's range: a larger number names no row

# a WebFinger resource in a URI scheme this server does not serve is a 404 (RFC 7033 4.5)
URI_SCHEME = re.compile(r'[A-Za-z][A-Za-z0-9+.-]*:')

def paged_outbox(outbox_id: str, total: int, items_from, extra: str = '') -> dict:
    """The outbox document a request asks for. `items_from(offset, limit)` lists one page's items. The collection
    itself keeps its first page inline, as before paging, for peers that read no further than it. `extra` follows
    each page's number in its address (a comments read's `&sort=`, spec 2026-12-24-c2s-sort-search-design R2)."""
    page = request.args.get('page')
    last = max(1, -(-total // OUTBOX_PAGE_SIZE))
    if page is None:
        return {"@context": default_context(), "type": "OrderedCollection", "id": outbox_id, "totalItems": total,
                "first": f"{outbox_id}?page=1{extra}", "last": f"{outbox_id}?page={last}{extra}",
                "orderedItems": items_from(0, OUTBOX_PAGE_SIZE)}
    # ASCII digits only ('²'.isdigit() is True, but int('²') raises), and at most 15 of them, which keeps int() off a
    # huge string; zero-padding is allowed and normalised away
    if not (page.isascii() and page.isdigit()) or len(page) > 15 or int(page) < 1:
        abort(400)
    page = int(page)
    if page > last:
        # past the end, empty and never queried, so OFFSET cannot run past the rows there are or overflow
        return {"@context": default_context(), "type": "OrderedCollectionPage", "id": f"{outbox_id}?page={page}{extra}",
                "partOf": outbox_id, "totalItems": total, "orderedItems": [], "prev": f"{outbox_id}?page={last}{extra}"}
    result = {"@context": default_context(), "type": "OrderedCollectionPage", "id": f"{outbox_id}?page={page}{extra}",
              "partOf": outbox_id, "totalItems": total,
              "orderedItems": items_from((page - 1) * OUTBOX_PAGE_SIZE, OUTBOX_PAGE_SIZE)}
    if page * OUTBOX_PAGE_SIZE < total:
        result['next'] = f"{outbox_id}?page={page + 1}{extra}"
    if page > 1:
        result['prev'] = f"{outbox_id}?page={page - 1}{extra}"
    return result


@bp.after_request
def ap_miss_is_not_cached(response):
    if response.status_code in (404, 410):
        response.headers['Cache-Control'] = AP_CACHE_MISS
    return response



@bp.route('/testredis')
@login_required
@admin_required
def testredis_get():
    # over the onion, the store the onion's state goes to (app/onion_store.py): nothing is written to the main Redis
    redis_client = app_pkg.onion_redis_client if is_onion_request() else get_redis_connection()
    x = None
    with onion_store_optional():
        redis_client.set("cowbell", "1", ex=600)
        x = redis_client.get('cowbell')
    if x is not None:
        return "Redis: OK"
    else:
        return "Redis: FAIL"


@bp.route('/.well-known/webfinger')
def webfinger():
    if requesting_domain := requestor_domain():
        if not hasattr(g, 'site'):
            g.site = db.session.get(Site, 1)
        if get_setting('use_allowlist') and g.site.allowlist_mode == ALLOWLIST_INTENSE:
            if not instance_allowed(requesting_domain):
                abort(403)
        else:
            if instance_banned(requesting_domain):
                abort(403)

    if request.args.get('resource'):
        # the host is part of the memo key: the same resource has another answer on each of our domains
        return process_webfinger_request(request.args.get('resource'), current_storefront().domain)
    else:
        abort(400)   # RFC 7033 4.2: an absent resource is a bad request


def _federating_feed_named(actor: str, domain: str):
    """The public local feed `actor` names on `domain`, or None: not a banned or deleted one, nor one a local-only
    account owns."""
    return Feed.query.filter(local_clause(Feed, f'{actor.strip()}@{domain}')).filter_by(
        public=True, banned=False, ap_deleted_at=None).filter(federating_feed_clause()).first()


def _canonical_name(row) -> str:
    """The name `row` (a local User, Community, Feed or Blocklist) is stored under: WebFinger's subject names the
    entity, so it carries this case whatever case the resource asked in."""
    if isinstance(row, User):
        return row.user_name
    if isinstance(row, Blocklist):
        return row.machine_name
    return row.name


def _comparable_url(url) -> str:
    """`url` reduced to what names a resource for _url_names: host and path, lowercased. The
    scheme is left out, as an http: resource has always named the https: entity. Only a URL whose host has already
    been read (url_host) or one of our own reaches this, so it parses."""
    parts = urlsplit(url)
    return f'{(parts.hostname or "").lower()}{parts.path.lower()}'


def _url_names(resource: str, row) -> bool:
    """Whether the URL `resource` is `row`'s own URL (its public URL or its actor id), so that a URL which merely ends
    in a name, `https://host/acct:x/alice`, does not resolve to alice."""
    wanted = _comparable_url(resource)
    return wanted in (_comparable_url(row.public_url()), _comparable_url(row.ap_profile_id or ''))


@cache.memoize(timeout=60)
def process_webfinger_request(resource, host):
    """WebFinger's answer to `resource` asked of `host`, one of our domains. Each federating domain answers only for
    its own rows, named on it (plan C3): a resource on another of our domains is that domain's to answer, so it is the
    404 an unknown one gets, and a local-only domain (the onion) answers none."""

    feed = False
    blocklist = False
    url_resource = False
    query = resource  # acct:alice@tada.club
    if query.startswith('acct:'):
        # everything after the scheme: a host with a port (`acct:alice@host:8443`) keeps it, as SERVER_NAME does
        actor, _, domain = query[len('acct:'):].partition('@')  # alice, tada.club
        # WebFinger is served over HTTPS only (RFC 7033 4), so an explicit :443 names the same server as none
        domain = domain.removesuffix(':443')
        if actor.startswith('~'):
            feed = True
            actor = actor[1:]
        elif actor.startswith('%'):
            blocklist = True
            actor = actor[1:]
    elif 'https:' in query or 'http:' in query:
        url_resource = True
        actor = query.split('/')[-1]
        # url_host, not furl(...).host: furl raises ValueError on a resource it cannot read ('https://[x'), which
        # was a 500. Such a URL names no host, so it is not on this instance.
        domain = url_host(query) or ''
    elif URI_SCHEME.match(query):
        abort(404)   # RFC 7033 4.5: any URI scheme may be asked about; one we hold nothing under names nothing here
    else:
        abort(400, description='Webfinger regex failed to match')

    # only answer for resources on this instance (any domain it answers on), not for a same-named actor elsewhere
    if not is_served_name(domain):
        abort(404)
    # and only for the domain asked, when it federates
    served = domain_for_host(host)
    if served is None or not served.federates or domain_for_host(domain) != served:
        abort(404)
    authority, base = domain_authority(served), domain_base_url(served)

    # special case: instance actor
    if actor == authority:
        webfinger_data = {
            "subject": f"acct:{actor}@{authority}",
            "aliases": [instance_actor_url(served)],
            "links": [
                {
                    "rel": "http://webfinger.net/rel/profile-page",
                    "type": "text/html",
                    "href": f"{base}/about"
                },
                {
                    "rel": "self",
                    "type": "application/activity+json",
                    "href": instance_actor_url(served),
                }
            ]
        }
        resp = jsonify(webfinger_data)
        resp.content_type = 'application/jrd+json'
        resp.headers.set('Cache-Control', 'public, max-age=15')
        resp.headers.add_header('Access-Control-Allow-Origin', '*')
        return resp

    object = None
    if blocklist:
        # blocklists are named on the primary domain only (Blocklist.public_url), so no other domain answers for one
        object = Blocklist.query.filter_by(machine_name=actor.strip().lower(), ap_id=None).first() \
            if served.is_primary else None
        type = 'Blocklist'
    elif not feed:
        # look for the User first, then the Community, then the Feed that matches
        type = 'Person'
        # not alt_user_name: that is the private-voting pseudonym, and resolving it would name its owner (D166)
        # the name on the domain the resource names, not on every domain that holds it
        user_clause = local_clause(User, f'{actor.strip()}@{domain}')
        community_clause = local_clause(Community, f'{actor.strip()}@{domain}')
        object = User.query.filter(user_clause).filter_by(deleted=False, banned=False).filter(
            federating_clause(User)).first()   # a local-only account or community does not exist to other servers
        if object is None:
            object = Community.query.filter(community_clause).filter_by(local_only=False, banned=False,
                                                                       ap_deleted_at=None).filter(
                federating_clause(Community)).first()
            type = 'Group'
            if object is None:
                object = _federating_feed_named(actor, domain)
                type = 'Feed'
    else:
        object = _federating_feed_named(actor, domain)
        type = 'Feed'

    if object is None:
        abort(404)
    if url_resource and not _url_names(query, object):
        abort(404)   # RFC 7033 4.4.1: a URL resource must identify the entity, not merely end in its name

    webfinger_data = {
        "subject": f"acct:{_canonical_name(object)}@{authority}",   # the stored name, not the case asked (RFC 7033 4.4.1)
        "aliases": [object.public_url()],
        "links": [
            {
                "rel": "http://webfinger.net/rel/profile-page",
                "type": "text/html",
                "href": object.public_url()
            },
            {
                "rel": "self",
                "type": "application/activity+json",
                "href": object.public_url(),
                "properties": {
                    "https://www.w3.org/ns/activitystreams#type": type
                }
            }
        ]
    }
    if isinstance(object, User):
        webfinger_data['links'].append({
          "rel": "https://w3id.org/fep/3b86/Create",
          "template": f"{base}/share?url=" + '{object}'
        })
    elif isinstance(object, Community):
        webfinger_data['links'].append({
            "rel": "https://w3id.org/fep/3b86/Follow",
            "template": "{object}/subscribe"
        })
    resp = jsonify(webfinger_data)
    resp.headers.add_header('Access-Control-Allow-Origin', '*')
    resp.headers.set('Cache-Control', 'public, max-age=15')
    resp.content_type = 'application/jrd+json'
    return resp


# The discovery documents below describe the federating domain the request came in on (plan C3): its URLs, its name
# and its own accounts and content. Each is cached per host (storefront_cache_key), so one domain's copy never answers
# another, and a local-only domain (the onion) answers none of them.

@bp.route('/.well-known/nodeinfo')
@cache.cached(timeout=3600, key_prefix=storefront_cache_key)
def nodeinfo():
    base = domain_base_url(federating_storefront())
    nodeinfo_data = {"links": [{"rel": "http://nodeinfo.diaspora.software/ns/schema/2.0",
                                "href": f"{base}/nodeinfo/2.0"},
                               {"rel": "http://nodeinfo.diaspora.software/ns/schema/2.1",
                                "href": f"{base}/nodeinfo/2.1"},
                               ]}
    return jsonify(nodeinfo_data)


@bp.route('/.well-known/host-meta')
@cache.cached(timeout=600, key_prefix=storefront_cache_key)
def host_meta():
    resp = make_response(
        '<?xml version="1.0" encoding="UTF-8"?>\n<XRD xmlns="http://docs.oasis-open.org/ns/xri/xrd-1.0">\n<Link rel="lrdd" template="https://' +
        domain_authority(federating_storefront()) + '/.well-known/webfinger?resource={uri}"/>\n</XRD>')
    resp.content_type = 'application/xrd+xml; charset=utf-8'
    return resp


@bp.route('/.well-known/host-meta.json')
@cache.cached(timeout=600, key_prefix=storefront_cache_key)
def host_meta_json():
    """The JRD form of host-meta (RFC 6415 section 3), the same lrdd template as the XML route above (C1 item 9)."""
    resp = jsonify({'links': [{'rel': 'lrdd',
                               'template': 'https://' + domain_authority(federating_storefront()) +
                                           '/.well-known/webfinger?resource={uri}'}]})
    resp.content_type = 'application/jrd+json'
    return resp


def nodeinfo_usage(domain) -> dict:
    """NodeInfo's `usage`: `domain`'s own federating accounts, posts and comments, on its instance row."""
    return {
        "users": {
            "total": users_total(federated=True, instance_id=domain.instance_id),
            "activeHalfyear": active_half_year(federated=True, instance_id=domain.instance_id),
            "activeMonth": active_month(federated=True, instance_id=domain.instance_id)
        },
        "localPosts": local_posts(federated=True, instance_id=domain.instance_id),
        "localComments": local_comments(federated=True, instance_id=domain.instance_id)
    }


def nodeinfo_response(document: dict):
    """A NodeInfo document as JSON whose media type names its schema, as the NodeInfo protocol asks:
    `application/json; profile="http://nodeinfo.diaspora.software/ns/schema/<version>#"`."""
    response = jsonify(document)
    response.content_type = f'application/json; profile="http://nodeinfo.diaspora.software/ns/schema/{document["version"]}#"'
    return response


# Jerboa is told Lemmy, and Pixelfed's app and PixelDroid Pixelfed (app.client_identity), so each document is cached
# per agent class and path, and says it varies by agent.
@bp.route('/nodeinfo/2.0')
@bp.route('/nodeinfo/2.0.json')
@bp.route(client_identity.PIXELFED_NODEINFO)   # Pixelfed's own path, which its app reads (ruling X1)
@cache.cached(timeout=3600, key_prefix=client_identity.nodeinfo_cache_key)
def nodeinfo2():
    domain = federating_storefront()
    nodeinfo_data = {
        "version": "2.0",
        "software": client_identity.software({
            "name": "piefed",
            "version": current_app.config["VERSION"]
        }),
        "protocols": [
            "activitypub"
        ],
        "usage": nodeinfo_usage(domain),
        "openRegistrations": nodeinfo_open_registrations(domain),
        # services and metadata are required by the NodeInfo 2.0 schema, as by 2.1's (metadata may be empty)
        "services": {
            "inbound": [],
            "outbound": []
        },
        "metadata": {}
    }
    if client_identity.is_pixeldroid():   # its config, without which it stops (ruling S6); the repository is ours
        nodeinfo_data["metadata"] = {"nodeName": g.site.name,
                                     "software": {"homepage": "https://join.piefed.social",
                                                  "repo": project_links().source_url},
                                     "config": pixelfed_configuration()}
    return client_identity.varying(nodeinfo_response(nodeinfo_data))


@bp.route('/nodeinfo/2.1')
@bp.route('/nodeinfo/2.1.json')
@cache.cached(timeout=3600, key_prefix=client_identity.nodeinfo_cache_key)
def nodeinfo21():
    domain = federating_storefront()
    nodeinfo_data = {
        "version": "2.1",
        "software": client_identity.software({
            "name": "piefed",
            "version": current_app.config["VERSION"],
            "repository": project_links().source_url,
            "homepage": "https://join.piefed.social"
        }),
        "protocols": [
            "activitypub"
        ],
        "usage": nodeinfo_usage(domain),
        "openRegistrations": nodeinfo_open_registrations(domain),
        "services": {
            "inbound": [],
            "outbound": []
        },
        "metadata": {
            "capabilities": [
                "fep-1b12",
                "fep-1a11",
                "fep-7888",
                "fep-c0e0",
                "fep-5feb"
            ]
        }
    }
    return client_identity.varying(nodeinfo_response(nodeinfo_data))


@bp.route('/api/v1/instance')
@cache.cached(timeout=3600, key_prefix=storefront_cache_key)
def api_v1_instance():
    domain = federating_storefront()
    return jsonify(mastodon_instance.instance_v1(domain, nodeinfo_usage(domain)))


@bp.route('/api/v2/instance')
@cache.cached(timeout=3600, key_prefix=storefront_cache_key)
def api_v2_instance():
    """Mastodon's, which an app reads before anyone signs in (plan W1.1)."""
    domain = federating_storefront()
    return jsonify(mastodon_instance.instance_v2(domain, nodeinfo_usage(domain)))


@bp.route('/api/v1/instance/domain_blocks')
@cache.cached(timeout=600, key_prefix=storefront_cache_key)   # per host, and none on a local-only one, as above
def domain_blocks():
    federating_storefront()   # a local-only domain lists no server's blocks
    use_allowlist = get_setting('use_allowlist', False)
    if use_allowlist:
        return jsonify([])
    else:
        retval = []
        for domain in BannedInstances.query.all():
            retval.append({
                'domain': domain.domain,
                'digest': sha256_digest(domain.domain),
                'severity': 'suspend',
                'comment': domain.reason if domain.reason else ''
            })
    return jsonify(retval)


@bp.route('/api/v3/federated_instances')
@cache.cached(timeout=600, key_prefix=storefront_cache_key)   # per host, and none on a local-only one, as above
def lemmy_federated_instances():
    federating_storefront()   # a local-only domain lists no peers
    instances = Instance.query.filter(Instance.id.not_in(hosted_instance_ids()), Instance.gone_forever == False).all()
    linked = []
    allowed = []
    blocked = []
    for instance in AllowedInstances.query.all():
        allowed.append({"id": instance.id, "domain": instance.domain, "published": utcnow(), "updated": utcnow()})
    for instance in BannedInstances.query.all():
        blocked.append({"id": instance.id, "domain": instance.domain, "published": utcnow(), "updated": utcnow()})
    for instance in instances:
        instance_data = {"id": instance.id, "domain": instance.domain, "published": instance.created_at.isoformat(),
                         "updated": instance.updated_at.isoformat()}
        if instance.software:
            instance_data['software'] = instance.software
        if instance.version:
            instance_data['version'] = instance.version
        if not any(blocked_instance.get('domain') == instance.domain for blocked_instance in blocked):
            linked.append(instance_data)
    return orjson_response({
        "federated_instances": {
            "linked": linked,
            "allowed": allowed,
            "blocked": blocked
        }
    })


@bp.route('/u/<actor>', methods=['GET', 'HEAD'])
def user_profile(actor):
    """ Requests to this endpoint can be for a JSON representation of the user, or a HTML rendering of their profile.
    The two types of requests are differentiated by the header """
    actor = actor.strip()
    split = split_local_name(actor)

    if '@' in actor and split is None:
        # don't provide activitypub info for remote users
        if is_activitypub_request():
            abort(400)
        user: User = User.query.filter_by(ap_id=actor.lower()).first()
    else:
        # a bare name is on the storefront's domain, name@host on that hosted domain: never the same name elsewhere
        name, domain = split if split is not None else ('', current_storefront())
        local = local_clause(User, actor)
        # deleted and banned local users are not served here, matching the
        # deleted=False/banned=False guards the webfinger lookup above applies
        # to its own User query.
        user: User = User.query.filter(local).filter_by(deleted=False, banned=False).first()
        if user is None and domain.is_primary:
            user = User.query.filter_by(ap_profile_id=f'{current_app.config["SERVER_URL"]}/u/{name.lower()}',
                                        deleted=False, banned=False, ap_id=None).first()
        if user is None and is_activitypub_request():
            # S3.2: a deleted account is gone for good, so peers are told to purge it. A ban (banned, not deleted)
            # stays a 404 -- it can be lifted. Account deletion sets both flags, so `deleted` decides.
            gone = User.query.filter(local, User.deleted.is_(True)).first()
            if gone is not None and not user_local_only(gone) and not owned_elsewhere(gone):
                return tombstone_response(gone.public_url(), 'Service' if gone.bot else 'Person')

    if user is None:
        user = resolve_remote_handle(actor)

    if user is not None:
        if (user_local_only(user) or owned_elsewhere(user)) and is_activitypub_request():
            abort(404)   # a local-only account does not exist to other servers, another of our domains' not here
        if request.method == 'HEAD':
            if is_activitypub_request():
                resp = jsonify('')
                resp.content_type = ap_media_type()
                return resp
            elif (user.deleted or user.banned) and current_user.is_anonymous:
                abort(404)  # what show_profile answers the same GET
            else:
                return ''
        if is_activitypub_request():
            home = owner_domain(user)
            base = domain_base_url(home)
            actor_data = person_document(user)   # one builder for this route and a profile change's Update (P4)
            resp = jsonify(actor_document(actor_data))
            resp.content_type = ap_media_type()
            resp.headers.set('Cache-Control', AP_CACHE_ACTOR)
            resp.headers.set('Vary', 'Accept')
            resp.headers.set('Link',
                             f'<{base}/u/{actor}>; rel="alternate"; type="text/html"')
            return resp
        else:
            if fediverse_preview.wants_preview() and user.ap_id is None and not user.deleted and not user.banned \
                    and not user_local_only(user) and not owned_elsewhere(user):
                # what the ActivityPub branch above serves an unsigned fetch, as a page a link preview reads
                return fediverse_preview.preview_response(
                    '@' + user.lemmy_link(), _('An account on %(site)s', site=g.site.name))
            return user_routes.show_profile(user)
    else:
        abort(404)


def resolve_remote_handle(actor: str):
    """Look up a remote handle this instance has not seen before, or return None.

    Gated three ways, and each guard is load-bearing:

    - Only handles (`name@server`) can be remote; a bare name is local or nothing.
    - Authenticated callers only. search_for_user() fetches a host taken from the
      URL, so without this an anonymous stranger could make this instance issue
      outbound requests to any host they choose, at any rate.
    - HTML requests only. A remote server sending an ActivityPub Accept header to
      /u/foo@bar.example is asking whether WE host that user; resolving it would
      answer the wrong question and let that server make us fetch a third host.

    search_for_user() raises for a banned instance rather than returning None
    (app/user/utils.py), so the caller falls through to its existing 404.
    """
    if is_activitypub_request():
        return None
    if '@' not in actor:   # an ATProto handle or DID: one stored for anyone, one looked up for a signed-in reader
        try:
            return atproto_actors.find(actor, fetch_new=current_user.is_authenticated)
        except Exception:
            return None
    if not current_user.is_authenticated:
        return None
    try:
        return search_for_user(actor)
    except Exception:
        return None


def local_actor_user(actor: str) -> User:
    """The local user an actor collection (`/u/<actor>/...`) belongs to, else abort with what user_profile answers
    an ActivityPub request: 410 for a deleted account (S3.2), 404 for a banned, unknown, remote or local-only one. The
    name is matched case-insensitively, as user_profile matches it."""
    local = local_clause(User, actor.strip())
    user = User.query.filter(local, User.deleted.is_(False), User.banned.is_(False)).first()
    if user is not None and not user_local_only(user) and not owned_elsewhere(user):
        return user
    gone = User.query.filter(local, User.deleted.is_(True)).first() if user is None else None
    abort(410 if gone is not None and not user_local_only(gone) and not owned_elsewhere(gone) else 404)


def count_only_collection(collection_id: str, total: int | None):
    """A user's followers or following collection (interop C1 item 6, owner ruling): the real count and no items, as
    D175 serves a community's followers, so no follower or followed account is disclosed. A `total` of None leaves
    the count out too: a person who discloses none of their followers (spec 2026-11-26-profile-privacy)."""
    collection = {"@context": default_context(), "type": "OrderedCollection", "id": collection_id,
                  "orderedItems": []}
    if total is not None:
        collection["totalItems"] = total
    resp = jsonify(collection)
    resp.content_type = ap_media_type()
    resp.headers.set('Cache-Control', AP_CACHE_COLLECTION)
    resp.headers.set('Vary', 'Accept')
    return resp


def user_outbox_rows(user: User, owner: bool = False):
    """One row per post or comment of local `user` that a logged-out viewer may see (interop C1 item 7), as
    (kind, id, posted_at) with kind 'post' or 'reply'. A subquery: the count and each page select from it.

    Seen by no viewer (visible_to_clause), narrowed to public (listable_clause), because post_to_page and
    comment_model_to_json address everything to Public and an unlisted object must not be republished as public.
    Not deleted, not under review, and not in a private, local-only or banned community (show_post answers a
    logged-out viewer 404 for a banned one), and not local-only itself (plan B task 8). A comment's post must pass
    the same tests a logged-out viewer's comment page puts it to: not deleted, published, not followers-only and not
    local-only. A community that deleted itself
    (Community.is_gone) stays readable, so what was posted there stays listed. A private message is a ChatMessage,
    never one of these rows. The author is already known to be active: local_actor_user refused a banned or deleted
    one.

    The user's microblog feed setting (app.microblog_feed) narrows it: by default only their posts in the microblogs
    community, their other posts too at `community`, and their comments only at `all`.

    `owner`: the outbox its owner reads with a token (C2S, spec 2026-12-18-c2s-api-design §3): their followers-only
    microblog posts too, whose Create is addressed to their followers, and whatever their feed setting; and their
    comments under any followers-only microblog post they can still open, theirs or another's (spec
    2026-12-19-c2s-inbox-read-design I6), which inherit followers-only; and their local-only posts and comments, which
    the public view leaves out (spec 2026-12-20-c2s-outbox-local-only-design L1, L2): stamped local-only, under a post
    stamped so, or in a local-only or private community, unless this storefront hides them from a signed-in reader
    (hidden_here) or, in a private community, the owner is no longer a member there who is not banned. readers_create
    addresses them to their community, never to Public (L3)."""
    shown = and_(visible_to_clause(Post, None), listable_clause(Post))
    own_followers_only = and_(Post.visibility == VISIBILITY_FOLLOWERS,
                              Post.community_id.in_(microblog_feed.microblog_community_ids()))
    if owner:
        shown = or_(shown, own_followers_only)
    if owner:   # L1, L2: what stays on this server too, as far as its owner may still see it
        member = exists().where(CommunityMember.community_id == Community.id, CommunityMember.user_id == user.id,
                                CommunityMember.is_banned.isnot(True))
        stays = [or_(Community.private.isnot(True), member), not_(hidden_here_clause(Post, True))]
    else:
        stays = [Post.local_only.isnot(True), Community.private.isnot(True), Community.local_only.isnot(True)]
    posts = (select(literal_column("'post'").label('kind'), Post.id.label('id'), Post.posted_at.label('posted_at'))
             .join(Community, Community.id == Post.community_id)
             .where(Post.user_id == user.id, Post.deleted == False, Post.status > POST_STATUS_REVIEWING, shown,
                    Community.banned.isnot(True), *stays))
    if not owner and not microblog_feed.shows_community_posts(user):
        posts = posts.where(Post.community_id.in_(microblog_feed.microblog_community_ids()))
    if not owner and not microblog_feed.shows_replies(user):
        return posts.subquery()
    replies_shown = and_(visible_to_clause(Post, None), visible_to_clause(PostReply, None), listable_clause(PostReply))
    if owner:   # under their own followers-only posts, or under one they can still open (I6, the Owner, 2026-12-19)
        replies_shown = or_(replies_shown, and_(own_followers_only, visible_to_clause(Post, user.id),
                                                PostReply.visibility == VISIBILITY_FOLLOWERS))
    replies = (select(literal_column("'reply'").label('kind'), PostReply.id.label('id'),
                      PostReply.posted_at.label('posted_at'))
               .join(Post, Post.id == PostReply.post_id)
               .join(Community, Community.id == Post.community_id)   # as the view routes judge it: post.community
               .where(PostReply.user_id == user.id, PostReply.deleted == False, Post.deleted == False,
                      Post.status > POST_STATUS_REVIEWING, replies_shown, Community.banned.isnot(True),
                      *((not_(hidden_here_clause(PostReply, True)),) if owner else (PostReply.local_only.isnot(True),)),
                      *stays))
    return union_all(posts, replies).subquery()


def user_outbox_page(rows, offset: int, limit: int, owner=None) -> list[dict]:
    """One page of a user outbox, newest first, as Create activities. One bounded query picks the page's rows out of
    the union (the (user_id, posted_at DESC) indexes serve both halves), then one query per kind loads them. `owner`:
    the owner reading their own view, whose items name their comments (C1 of 2026-12-20-c2s-comments-read-design)."""
    page = db.session.execute(select(rows.c.kind, rows.c.id)
                              .order_by(desc(rows.c.posted_at).nulls_last(), desc(rows.c.id), rows.c.kind)
                              .offset(offset).limit(limit)).all()
    posts = {post.id: post for post in Post.query.filter(Post.id.in_([row.id for row in page if row.kind == 'post']))}
    replies = {reply.id: reply for reply in
               PostReply.query.filter(PostReply.id.in_([row.id for row in page if row.kind == 'reply']))}
    # Task 10 review M3: a row hard-purged between the two queries is left out, not a KeyError
    loaded = [(posts if row.kind == 'post' else replies).get(row.id) for row in page]
    return [readers_create(obj, owner) for obj in loaded if obj is not None]


@bp.route('/u/<actor>/outbox', methods=['GET'])
def user_outbox(actor):
    # D177 (owner ruling): a browser asking for a collection is sent to the page of the actor it belongs to,
    # as the actor endpoints negotiate
    if not is_activitypub_request():
        return redirect(url_for('activitypub.user_profile', actor=actor))
    user = local_actor_user(actor)
    owner = False
    if 'Authorization' in request.headers:   # C2S (spec 2026-12-18-c2s-api-design §3): its owner's, widened
        owner = c2s.reads_own_outbox(user)
        if not isinstance(owner, bool):
            return owner   # a token that does not check out, or the owner's without read:statuses
        if not owner and (refused := bearer_read_refused()) is not None:
            return refused   # secure mode let it in for its token alone, and the token is not the owner's
    rows = user_outbox_rows(user, owner=owner)
    total = db.session.scalar(select(func.count()).select_from(rows))
    outbox = paged_outbox(f"{user.public_url()}/outbox", total,
                          lambda offset, limit: user_outbox_page(rows, offset, limit, user if owner else None))
    if owner:
        outbox['@context'] = default_context() + [c2s_terms(user)]   # its items' `comments` (C1)
    resp = jsonify(outbox)
    resp.content_type = ap_media_type()
    resp.headers.set('Cache-Control', 'private, no-store' if owner else AP_CACHE_COLLECTION)
    resp.headers.set('Vary', 'Accept, Authorization')
    return resp


@bp.route('/u/<actor>/inbox', methods=['GET'])
def read_user_inbox(actor):
    """The owner reads their inbox (C2S stage 2, spec 2026-12-19-c2s-inbox-read-design §5): their feed, built on
    request, as an OrderedCollection whose pages run newest first by a `max_id` cursor."""
    if not is_activitypub_request():   # D177, as the outbox
        return redirect(url_for('activitypub.user_profile', actor=actor))
    user = local_actor_user(actor)
    if (refused := c2s.inbox_reader_refused(user)) is not None:
        return refused
    inbox = f"{user.public_url()}/inbox"
    if 'page' not in request.args:
        document = {"@context": default_context(), "type": "OrderedCollection", "id": inbox,
                    "first": f"{inbox}?page=true"}
    else:
        rows, cursor, more = c2s.inbox_page(user, OUTBOX_PAGE_SIZE)
        this_page = f"{inbox}?page=true" + (f"&max_id={cursor}" if cursor is not None else '')
        document = {"@context": default_context() + [c2s_terms(user)], "type": "OrderedCollectionPage",
                    "id": this_page, "partOf": inbox, "orderedItems": [readers_create(row, user) for row in rows]}
        if more:
            document['next'] = f"{inbox}?page=true&max_id={status_id(rows[-1])}"
    resp = jsonify(document)
    resp.content_type = ap_media_type()
    resp.headers.set('Cache-Control', 'private, no-store')
    resp.headers.set('Vary', 'Accept, Authorization')
    return resp


@bp.route('/u/<actor>/outbox', methods=['POST'])
@require_oauth()
def post_outbox(actor):
    """The C2S outbox POST (spec 2026-12-18-c2s-api-design §2): the token's person's own outbox, else 403."""
    return c2s.post_outbox(local_actor_user(actor), readers_create)


@bp.route('/u/<actor>/featured', methods=['GET'])
def user_featured(actor):
    """The person's pinned posts (modern UI P4, MU19): the actor's `featured`, an OrderedCollection in their order, as
    Mastodon serves and reads one. Only posts still open to anyone are named, whatever was pinned."""
    if not is_activitypub_request():
        return redirect(url_for('activitypub.user_profile', actor=actor))
    user = local_actor_user(actor)
    posts = [post for post in (db.session.get(Post, pin.post_id) for pin in pins_of(user)) if pinnable(post, user)]
    collection = {'@context': default_context(), 'type': 'OrderedCollection', 'id': f'{user.public_url()}/featured',
                  'totalItems': len(posts), 'orderedItems': [post_to_page(post) for post in posts]}
    resp = jsonify(collection)
    resp.content_type = ap_media_type()
    resp.headers.set('Cache-Control', AP_CACHE_COLLECTION)
    resp.headers.set('Vary', 'Accept')
    return resp


@bp.route('/c/<actor>', methods=['GET'])
def community_profile(actor):
    """ Requests to this endpoint can be for a JSON representation of the community, or a HTML rendering of it.
        The two types of requests are differentiated by the header """
    actor = actor.strip()
    if '@' in actor and split_local_name(actor) is None:
        # don't provide activitypub info for remote communities
        if is_activitypub_request():
            abort(400)
        community: Community = Community.query.filter_by(ap_id=actor.lower(), banned=False).first()
    else:
        # by name on its domain, not by a URL built from SERVER_NAME: a community owned by another domain has that
        # domain's URL, and a name another domain holds too is not this one
        community: Community = Community.query.filter(local_clause(Community, actor),
                                                      Community.banned.is_(False)).first()
        if community is None and actor.lower() == MICROBLOGS_COMMUNITY_NAME:
            # every domain has a microblogs community, made on first use; the onion's is the primary's (spec
            # 2026-12-09-per-domain-microblogs-design.md)
            community = find_microblogging_community(current_storefront())
        actor = community.name if community is not None else actor.lower()   # the stored name, whatever the casing
    if community is not None:
        if is_activitypub_request():
            if community_local_only(community) or owned_elsewhere(community):
                abort(404)   # a local-only community does not exist to other servers, another of our domains' not here
            if community.local_only or community.private:
                abort(403)
            resp = jsonify(actor_document(community_actor_data(community)))
            resp.content_type = ap_media_type()
            resp.headers.set('Cache-Control', AP_CACHE_ACTOR)
            resp.headers.set('Vary', 'Accept')
            resp.headers.set('Link',
                             f'<{owner_base(community)}/c/{actor.lower()}>; rel="alternate"; type="text/html"')
            return resp
        else:  # browser request - return html
            if fediverse_preview.wants_preview() and community.ap_id is None and not community.local_only \
                    and not community.private and not community_local_only(community) \
                    and not owned_elsewhere(community):
                # what the ActivityPub branch above serves an unsigned fetch, as a page a link preview reads
                return fediverse_preview.preview_response(
                    community.lemmy_link(), _('A community on %(site)s', site=g.site.name))
            return community_routes.show_community(community, merged=merged_view(actor, community))
    else:
        # A server view of the microblogs community (spec 2026-10-08). An ActivityPub request for an
        # @ path was already refused with 400 above, so this only ever renders HTML.
        server_view = community_live.microblog_server_view(actor) if '@' in actor else None
        if server_view is not None:
            return community_routes.show_community(find_microblogging_community(current_storefront()),
                                                   from_instance=server_view)
        # A bare name, for a reader without instance details: one they joined, else any (spec 2026-11-19)
        resolved = None if '@' in actor or is_activitypub_request() or plain_names.instance_details_shown() \
            else plain_names.resolve_community_name(actor)
        if resolved is not None:
            return community_routes.show_community(resolved, merged=merged_view(actor, resolved))
        if is_activitypub_request():
            abort(404)
        elif current_user.is_authenticated and "@" in actor:
            flash(_("Community not found on this instance"))
            part = actor.split('@')
            return redirect(url_for("community.lookup", community=part[0], domain=part[1]))
        elif current_user.is_authenticated:
            flash(_("Community not found on this instance"))
            return redirect(url_for("community.add_local"))
        else:
            abort(404)


def merged_view(actor: str, community):
    """The same-named communities a bare `/c/<actor>` shows together with `community`, `community` first; None when
    it shows `community` alone (spec 2026-11-19, "The merged view")."""
    members = plain_names.merged_view_members(actor)
    return members if len(members) > 1 and members[0].id == community.id else None


@bp.route('/c/<actor>/subscribe', methods=['GET'])
def community_profile_subscribe(actor):
    # For use by FEP 3b86, activity intents. See webfinger(). The community page, where
    # Join is a CSRF-checked form: community.subscribe is POST-only (D994 sibling).
    return redirect(url_for('activitypub.community_profile', actor=actor))


def _unsigned_relay_forward(request, request_json, saved_json, activity_type):
    """The answer to a forward an accepted relay HTTP-signed whose body carries no verifiable LD signature, or None
    when no accepted relay signed it (spec 2026-10-13)."""
    relay = relay_inbound.relay_for_forwarded(request)
    if relay is None:
        return None
    return relay_inbound.accept_unsigned_forward(relay, request_json, saved_json, activity_type)


@bp.route('/inbox', methods=['POST'])
def shared_inbox():
    try:
        request_json = request.get_json(force=True)
    except werkzeug.exceptions.BadRequest as e:
        log_incoming_ap('', APLOG_NOTYPE, APLOG_FAILURE, None, 'Unable to parse json body: ' + e.description +  str(request.user_agent))
        return '', 400
    except BlockingIOError:
        log_incoming_ap('', APLOG_NOTYPE, APLOG_FAILURE, None, 'Client disconnected while sending JSON body ' + str(request.user_agent))
        return '', 400

    if request_json is None:
        log_incoming_ap('', APLOG_NOTYPE, APLOG_FAILURE, None, 'Empty JSON body ' + str(request.user_agent))
        return "", 400

    pause_federation = app_pkg.redis_client.get('pause_federation')
    if pause_federation == '1': # temporary pause as this instance is overloaded
        return '', 429
    elif pause_federation == '666':
        return '', 410 # this instance has been permanently closed down, everyone should stop sending to it.

    g.site = db.session.get(Site, 1)  # g.site is not initialized by @app.before_request when request.path == '/inbox'
    store_ap_json = g.site.log_activitypub_json or False
    # a copy: LDSignature.verify_signature pops `signature` from request_json, which the log must keep
    saved_json = copy.deepcopy(request_json) if store_ap_json else None

    if not isinstance(request_json, dict) or not 'id' in request_json or not 'type' in request_json or \
            not 'actor' in request_json or not 'object' in request_json:   # a list or str passes `in`
        log_incoming_ap('', APLOG_NOTYPE, APLOG_FAILURE, saved_json, 'Missing minimum expected fields in JSON')
        return '', 200

    # interop C1 item 8: the checks below read one type each. request_json stays as sent, for the LD signature.
    typed_json = normalise_activity_types(request_json)
    if typed_json is None:
        log_incoming_ap(request_json['id'], APLOG_NOTYPE, APLOG_FAILURE, saved_json, NO_STRING_TYPE_MESSAGE)
        return '', 200

    id = request_json['id']
    if typed_json['type'] == 'Announce' and isinstance(typed_json['object'], dict):
        object = typed_json['object']
        if object_has_missing_fields(object):
            if 'type' in object and (object['type'] == 'Page' or object['type'] == 'Note'):
                log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_IGNORED, saved_json, 'Intended for Mastodon')
            else:
                log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_FAILURE, saved_json,
                                'Missing minimum expected fields in JSON Announce object')
            return '', 200

        # by its domain, any federating one of ours (plan C3): not a prefix, which took a lookalike host for ours
        if 'actor' in object and is_federating_url(object['actor']):
            log_incoming_ap(id, APLOG_DUPLICATE, APLOG_IGNORED, saved_json,
                            'Activity about local content which is already present')
            return '', 200

        id = object['id']

    if g.site.allowlist_mode >= ALLOWLIST_STRONG and 'actor' in request_json:
        try:
            actor_host = furl(request_json['actor']).host
        except ValueError:   # an unbalanced IPv6 bracket, a port out of range: no host to allow
            actor_host = None
        if not instance_allowed(actor_host):
            return '', 403

    # Something is sending same activity multiple times. A Follow or vote goes on to its signature check, so that a
    # duplicate one is parked only once verified (R-UNDORELEASE, _park_duplicate)
    if typed_json['type'] not in DEFERRABLE_TYPES and \
            app_pkg.redis_client.exists(activity_dedupe_key(id, request_json['actor'])):
        log_incoming_ap(id, APLOG_DUPLICATE, APLOG_IGNORED, saved_json, UNVERIFIED_DUPLICATE_MESSAGE)
        return '', 200

    # Ignore unutilised PeerTube activity
    if isinstance(request_json['actor'], str) and request_json['actor'].endswith('accounts/peertube'):
        log_incoming_ap(id, APLOG_PT_VIEW, APLOG_IGNORED, saved_json, 'PeerTube View or CacheFile activity')
        return ''

    try:
        HttpSignature.precheck(request)
    except VerificationFormatError as e:
        log_incoming_ap(id, APLOG_NOTYPE, APLOG_FAILURE, saved_json, 'Precheck failed: ' + str(e))
        return '', 400

    answered = relay_inbound.relay_actor_gate(request, typed_json)   # after the precheck; relays (spec 2026-10-08): never a User row
    if answered is not None:
        return answered

    # Ignore account deletion requests from users that do not already exist here
    account_deletion = False
    if typed_json['type'] == 'Delete' and 'object' in request_json and isinstance(request_json['object'], str) and \
            request_json['actor'] == request_json['object']:
        account_deletion = True
        actor = db.session.query(User).filter_by(ap_profile_id=request_json['actor'].lower()).first()
        if not actor:
            # interop C1 item 10: a known Group deleting itself goes to the dispatcher, which verifies it at the origin
            actor = db.session.query(Community).filter_by(ap_profile_id=request_json['actor'].lower()).first()
            account_deletion = False
            if not actor:
                log_incoming_ap(id, APLOG_DELETE, APLOG_IGNORED, saved_json, 'Does not exist here')
                return '', 200
    else:
        actor = find_actor_or_create_cached(request_json['actor'])

    if not actor:
        actor_name = request_json['actor']
        log_incoming_ap(id, APLOG_NOTYPE, APLOG_FAILURE, saved_json, f'Actor could not be found 1 - : {actor_name}, actor object: {actor}')
        return '', 200

    #if actor.is_local():  # should be impossible (can be Announced back, but not sent without access to privkey)
    #    log_incoming_ap(id, APLOG_NOTYPE, APLOG_FAILURE, saved_json, 'ActivityPub activity from a local actor')
    #    return '', 200

    bounced = False
    ld_signed = False   # R-LDDOWNGRADE: accepted on an LD signature, so content comes from the origin
    try:
        verify_with_key_refresh(request, actor, POST_REQUIRED)
    except VerificationError as e:
        bounced = True
        # HTTP sig will fail if a.gup.pe or PeerTube have bounced a request, so check LD sig instead
        if 'signature' in request_json:
            try:
                LDSignature.verify_signature(request_json, actor.public_key)
            except VerificationError as e:
                forwarded = _unsigned_relay_forward(request, request_json, saved_json, typed_json['type'])
                if forwarded is not None:
                    return forwarded
                log_incoming_ap(id, APLOG_NOTYPE, APLOG_FAILURE, saved_json, 'Could not verify LD signature: ' + str(e))
                return '', 400
            ld_signed = True
        # no HTTP sig, and no LD sig, so reduce the inner object to just its remote ID, and then fetch it and check it in process_inbox_request()
        # Removed due to potential security issues. This will probably break PeerTube federation, unfortunately.
        #elif ((request_json['type'] == 'Create' or request_json['type'] == 'Update') and
        #      isinstance(request_json['object'], dict) and 'id' in request_json['object'] and isinstance(
        #            request_json['object']['id'], str)):
        #    request_json['object'] = request_json['object']['id']
        else:
            forwarded = _unsigned_relay_forward(request, request_json, saved_json, typed_json['type'])
            if forwarded is not None:
                return forwarded
            log_incoming_ap(id, APLOG_NOTYPE, APLOG_FAILURE, saved_json, 'Could not verify HTTP signature: ' + str(e))
            return '', 400

    relay = relay_inbound.relay_for_forwarded(request) if bounced else None   # relays: a Mastodon-style relay signs forwards
    # S2.2: the HTTP signature verified with the actor's key, but a keyId on another host is accepted only when the
    # body carries the actor's LD signature or an accepted relay made the HTTP signature
    # compared as origins: a port other than the default is another server, an IDN host one in either spelling
    key_host = comparable_authority(request_key_id(request) or '')
    if not bounced and key_host != comparable_authority(actor.ap_profile_id):
        current_app.logger.info(f'Signature keyId host {key_host} differs from actor host '
                                f'{comparable_authority(actor.ap_profile_id)}')
        ld_signed = _ld_signature_verifies(request_json, actor)
        if not ld_signed:
            relay = relay_inbound.relay_for_forwarded(request)
            if relay is None:
                log_incoming_ap(id, APLOG_NOTYPE, APLOG_FAILURE, saved_json, 'Signature keyId host does not match actor')
                return '', 400

    # Remembered only once the signature has verified, so a forged request reusing a genuine activity's id cannot
    # make this instance drop the genuine one. set(nx=True) is also the gate for two deliveries verified at once.
    # I1: signed by the actor's own key over HTTP -- not bounced, not accepted on an LD signature, not via a relay
    http_signed = not bounced and not ld_signed and relay is None
    if not claim_activity(id, request_json['actor']):
        _park_duplicate(id, request_json['actor'], typed_json, request, http_signed)
        log_incoming_ap(id, APLOG_DUPLICATE, APLOG_IGNORED, saved_json,
                        f'{LD_SIGNED_LOG_PREFIX}: Already aware of this activity' if ld_signed else 'Already aware of this activity')
        return '', 200

    try:
        # the instance's stats are written at most once a minute, to reduce DB writes
        now_minute = utcnow().replace(second=0, microsecond=0)
        if actor.instance_id and (actor.instance.last_seen is None or
                                  actor.instance.last_seen.replace(second=0, microsecond=0) != now_minute):
            actor.instance.last_seen = utcnow()
            actor.instance.dormant = False
            actor.instance.gone_forever = False
            actor.instance.failures = 0
        # the address is the audit trail, so it is not held to the minute above: written whenever it changes (a bounced
        # or LD-signed activity blanks it at once), and not otherwise, which keeps upstream's fewer writes
        if actor.instance_id and not request.environ.get(PARKED_RERUN_ENVIRON):   # a re-run has no sender address (M6)
            address = '' if bounced else audit_field(ip_address())
            if address is not KEEP and address != actor.instance.ip_address:
                apply_audit(actor.instance, 'ip_address', address)
        db.session.commit()

        # When a user is deleted, the only way to be fairly sure they get deleted everywhere is to tell the whole fediverse.
        # Earlier check means this is only for users that already exist, processing it here means that http signature will have been verified
        # relay_id and ld_signed are passed only when set: a worker still running the previous code (rolling deploy)
        # would reject the unexpected keyword
        ld_kwargs = {'ld_signed': True} if ld_signed else {}
        if account_deletion == True:
            if current_app.debug:
                process_delete_request(request_json, store_ap_json, **ld_kwargs)
            else:
                process_delete_request.delay(request_json, store_ap_json, **ld_kwargs)
            return ''

        relay_kwargs = {'relay_id': relay.id} if relay else {}
        relay_kwargs.update(ld_kwargs)
        delivery_signed_at = signed_at(request) if http_signed else None
        if delivery_signed_at is not None:   # an Undo's is compared with a parked request's; only when set, as above
            relay_kwargs['signed_time'] = delivery_signed_at
        if current_app.debug:
            process_inbox_request(request_json, store_ap_json, **relay_kwargs)
        else:
            process_inbox_request.delay(request_json, store_ap_json, **relay_kwargs)

        return ''
    except Exception:
        release_activity(id, request_json['actor'])   # R-DEDUPEUNDO: never handed on, so the retry must be processed
        raise


@bp.route('/actor/inbox', methods=['POST'])
def instance_actor_inbox():
    """/actor's own inbox (interop D24 proactive sync): the actor document advertises it, and a peer that ignores
    sharedInbox delivers a synced channel's Accept and posts here."""
    return shared_inbox()


@bp.route('/site_inbox', methods=['POST'])
def site_inbox():
    return shared_inbox()


@bp.route('/u/<actor>/inbox', methods=['POST'])
def user_inbox(actor):
    return shared_inbox()


@bp.route('/c/<actor>/inbox', methods=['POST'])
def community_inbox(actor):
    return shared_inbox()


# The messages shared_inbox logs when an activity fails signature checking. replay_inbox_request skips those
# checks, so the admin replay refuses to re-run a row logged with one of these.
# Logged before any signature check, so the stored JSON is whatever anyone sent with a known id: never replayed.
UNVERIFIED_DUPLICATE_MESSAGE = 'Already aware of this activity (before any signature check)'
UNVERIFIED_LOG_MESSAGES = (UNVERIFIED_DUPLICATE_MESSAGE,)

SIGNATURE_FAILURE_MESSAGES = ('Precheck failed', 'Could not verify LD signature', 'Could not verify HTTP signature',
                              'Signature keyId host does not match actor')


def _park_duplicate(activity_id, actor, typed_json, request, http_signed) -> None:
    """Park a verified Follow or vote dropped as a duplicate, for DEFERRED_SECONDS (R-UNDORELEASE). PeerTube sends
    Undo(X) and the new X reusing X's id at once; if the new one lands first, the Undo's release runs it again
    (_release_undone). One per id: a later duplicate replaces it.

    Only an HTTP-signed copy with a signed time (security review I1 and its follow-up): an LD-signed copy anyone
    holding it could deliver, or one whose Date the signature does not cover, is never parked. The signed time is
    kept, and the Undo's release runs the copy only if it was signed no earlier than the Undo (parked_request), so a
    sender's retry of the old activity cannot reverse a later Undo.

    Bounded (security review, 2026-10-16): only a duplicate of an id accepted from this same actor as this same type
    (mark_accepted), so the parked copy is one an Undo may release; at most DEFERRED_MAX_BYTES stored, the path, the
    headers the signature checks read, the base64 body and the signed time together (M4); and at most
    DEFERRED_PER_HOST per sending host in a fixed window of DEFERRED_SECONDS (I2)."""
    body = request.get_data()
    duplicate_signed_at = signed_at(request) if http_signed else None
    if typed_json['type'] not in DEFERRABLE_TYPES or len(body) > DEFERRED_MAX_BYTES or duplicate_signed_at is None \
            or app_pkg.redis_client.get(activity_accepted_key(activity_id, actor)) != f"{typed_json['type']}|{actor}":
        return
    blob = json.dumps({'path': request.full_path if request.query_string else request.path,
                       'headers': {name: request.headers[name] for name in DEFERRED_HEADERS if name in request.headers},
                       'body': base64.b64encode(body).decode('ascii'), 'signed_at': duplicate_signed_at})
    if len(blob) > DEFERRED_MAX_BYTES:
        return
    # A fixed window (review I2): the TTL is set only when the counter is created, in the same transaction as the
    # INCR, so a host that keeps parking cannot keep its window open
    counter = app_pkg.redis_client.pipeline()
    counter.set(deferred_count_key(actor), 0, ex=DEFERRED_SECONDS, nx=True)
    counter.incr(deferred_count_key(actor))
    _, parked_now = counter.execute()
    if parked_now > DEFERRED_PER_HOST:
        return
    app_pkg.redis_client.set(deferred_key(activity_id, actor), blob, ex=DEFERRED_SECONDS)


def _release_undone(undo, announced, types) -> None:
    """release_undone_activity, then the activity parked under the released id, if any, through the inbox again."""
    parked = release_undone_activity(undo, announced, types)
    if parked is None:
        return
    if current_app.debug:
        rerun_parked_request(parked)
    else:
        rerun_parked_request.delay(parked)


@celery.task
def rerun_parked_request(parked):
    """Run a parked inbox request again, as it was sent: shared_inbox checks its signature and claims its id anew.
    An answer other than success is logged (M6): one shared_inbox gives without a row of its own, a 429 while
    federation is paused say, would otherwise leave no trace of the activity."""
    body = base64.b64decode(parked['body'])
    with current_app.test_request_context(parked['path'], method='POST', base_url=current_app.config['SERVER_URL'],
                                          headers=parked['headers'], input_stream=io.BytesIO(body),
                                          content_length=len(body), environ_overrides={PARKED_RERUN_ENVIRON: True}):
        response = shared_inbox()
    status = response[1] if isinstance(response, tuple) else 200
    if status != 200:
        log_incoming_ap(json.loads(body).get('id', ''), APLOG_NOTYPE, APLOG_FAILURE, None,
                        f'Parked request re-run answered {status}')


def _follow_request_sender(session, follow_uri: str):
    """The member who sent the Follow an Accept or Reject names only by its id, or None when the id names no request
    this instance holds. a.gup.pe answers a community join so: the id ends in the CommunityJoinRequest's uuid, or its
    number in older ids. A peer may answer a member's user Follow so too, AS2 letting `object` be the activity's URI
    (audit F3): that id ends in the UserFollowRequest's uuid (follows._send_user_follow). Who may answer is still
    bound by the caller, which looks the request up again by the answering actor. A last segment that is neither a
    uuid nor a number names nothing (it used to reach Postgres and raise)."""
    token = follow_uri.split('/')[-1]
    try:
        request_uuid = uuid.UUID(token)
    except ValueError:
        request_uuid = None
    if request_uuid is not None:
        request = session.query(CommunityJoinRequest).filter_by(uuid=request_uuid).first() or \
            session.query(UserFollowRequest).filter_by(uuid=request_uuid).first()
    elif token.isascii() and token.isdigit() and int(token) <= POSTGRES_INTEGER_MAX:   # an old-style join request
        request = session.get(CommunityJoinRequest, int(token))
    else:
        request = None
    return session.get(User, request.user_id) if request else None


def _ld_signature_verifies(request_json, actor) -> bool:
    if 'signature' not in request_json:
        return False
    try:
        LDSignature.verify_signature(request_json, actor.public_key)
        return True
    except VerificationError:
        return False


def replay_inbox_request(request_json):
    if not 'id' in request_json or not 'type' in request_json or not 'actor' in request_json or not 'object' in request_json:
        log_incoming_ap('', APLOG_NOTYPE, APLOG_FAILURE, request_json, 'REPLAY: Missing minimum expected fields in JSON')
        return

    id = request_json['id']
    typed_json = normalise_activity_types(request_json) or request_json   # process_inbox_request refuses a None
    if typed_json['type'] == 'Announce' and isinstance(typed_json['object'], dict):
        object = typed_json['object']
        if object_has_missing_fields(object):
            if 'type' in object and (object['type'] == 'Page' or object['type'] == 'Note'):
                log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_IGNORED, request_json, 'REPLAY: Intended for Mastodon')
            else:
                log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_FAILURE, request_json, 'REPLAY: Missing minimum expected fields in JSON Announce object')
            return

        if 'actor' in object and is_federating_url(object['actor']):
            log_incoming_ap(id, APLOG_DUPLICATE, APLOG_IGNORED, request_json, 'REPLAY: Activity about local content which is already present')
            return

    # Ignore unutilised PeerTube activity
    if 'actor' in request_json and isinstance(request_json['actor'], str) and request_json['actor'].endswith('accounts/peertube'):
        log_incoming_ap(id, APLOG_PT_VIEW, APLOG_IGNORED, request_json, 'REPLAY: PeerTube View or CacheFile activity')
        return

    # Ignore account deletion requests from users that do not already exist here
    account_deletion = False
    if (typed_json['type'] == 'Delete' and
            'object' in request_json and isinstance(request_json['object'], str) and
            request_json['actor'] == request_json['object']):
        account_deletion = True
        actor = db.session.query(User).filter_by(ap_profile_id=request_json['actor'].lower()).first()
        if not actor:
            # as shared_inbox: a known Group deleting itself goes to the dispatcher, which verifies it at the origin
            actor = db.session.query(Community).filter_by(ap_profile_id=request_json['actor'].lower()).first()
            account_deletion = False
            if not actor:
                log_incoming_ap(id, APLOG_DELETE, APLOG_IGNORED, request_json, 'REPLAY: Does not exist here')
                return
    else:
        actor = find_actor_or_create_cached(request_json['actor'])

    if not actor:
        actor_name = request_json['actor']
        log_incoming_ap(id, APLOG_NOTYPE, APLOG_FAILURE, request_json, f'REPLAY: Actor could not be found 1: {actor_name}')
        return

    if actor.is_local():  # should be impossible (can be Announced back, but not sent back without access to privkey)
        log_incoming_ap(id, APLOG_NOTYPE, APLOG_FAILURE, request_json, 'REPLAY: ActivityPub activity from a local actor')
        return

    # When a user is deleted, the only way to be fairly sure they get deleted everywhere is to tell the whole fediverse.
    if account_deletion == True:
        process_delete_request(request_json, True)
        return

    process_inbox_request(request_json, True)

    return


@celery.task
def process_inbox_request(request_json, store_ap_json, relay_id=None, announce_verified=False, ld_signed=False,
                          signed_time=None):
    with current_app.app_context():
        session = get_task_session()
        token = current_relay_id.set(relay_id)   # new_post records it as post.relay_id; reset in the finally
        signed_at_token = current_signed_at.set(signed_time)   # an Undo's, for parked_request (R-UNDORELEASE)
        ld_token = current_ld_signed.set(ld_signed)   # log_incoming_ap marks this delivery's rows unreplayable
        as_sent_token = current_as_sent.set(None)   # set below once the dispatched copy is final
        try:
            # patch_db_session makes all db.session.whatever() use the session created with get_task_session, to guarantee proper connection clean-up at the end of the task.
            # although process_inbox_request uses session instead of db.session, many of the functions it calls, like find_actor_or_create_cached, do not which makes this necessary.
            with patch_db_session(session):
                # interop C1 item 8: dispatch reads one type each, on a copy; raw_json is what was sent, and is what
                # the logs store. First, so the relay filter and the LD downgrade below read the type dispatch uses.
                raw_json = request_json
                request_json = normalise_activity_types(raw_json)
                had_array_type = request_json is not raw_json   # saved_json below
                if request_json is None:
                    log_incoming_ap(raw_json.get('id', ''), APLOG_NOTYPE, APLOG_FAILURE,
                                    raw_json if store_ap_json else None, NO_STRING_TYPE_MESSAGE)
                    return
                if relay_id is not None:   # relays: a forwarded activity is kept only when top-level and wanted
                    allowed, reason = relay_inbound.relayed_activity_allowed(request_json)
                    if not allowed:
                        log_incoming_ap(request_json.get('id', ''), APLOG_NOTYPE, APLOG_IGNORED,
                                        raw_json if store_ap_json else None, reason)
                        return
                if ld_signed:   # R-LDDOWNGRADE: an LD signature vouches for who and which object, not content
                    verified, reason = verify_ld_accepted_activity(request_json)
                    if verified is None:
                        log_incoming_ap(request_json.get('id', ''), APLOG_NOTYPE, APLOG_FAILURE,
                                        raw_json if store_ap_json else None, f'LD-signed activity dropped: {reason}')
                        return
                    request_json = verified
                # For an Announce, Accept, or Reject, we have the community/feed, and need to find the user
                # For everything else, we have the user, and need to find the community/feed
                # Benefits of always using request_json['actor']:
                #   It's the actor who signed the request, and whose signature has been verified
                #   Because of the earlier check, we know that they already exist, and so don't need to check again
                #   Using actors from inner objects has a vulnerability to spoofing attacks (e.g. if 'attributedTo' doesn't match the 'Create' actor)
                # An LD-accepted activity keeps logging the verified document, as before, unless a type was an array:
                # then the document as sent, which is what the LD signature covers (replay refuses LD-signed rows)
                saved_json = (request_json if ld_signed and not had_array_type else raw_json) if store_ap_json else None
                if had_array_type:   # rows handlers write from request_json store the document as sent too
                    current_as_sent.set((request_json, raw_json))
                id = request_json['id']
                actor_id = request_json['actor']
                if isinstance(actor_id, dict):  # Discourse does this
                    if 'id' not in actor_id:
                        log_incoming_ap(id, APLOG_NOTYPE, APLOG_FAILURE, saved_json, 'Actor object has no id')
                        return
                    actor_id = actor_id['id']
                feed = community = user = blocklist = None
                if request_json['type'] == 'Announce' or request_json['type'] == 'Accept' or request_json['type'] == 'Reject':
                    community = find_actor_or_create_cached(actor_id, community_only=True, create_if_not_found=False)
                    if not community:
                        feed = find_actor_or_create_cached(actor_id, feed_only=True, create_if_not_found=False)
                        if not feed:
                            blocklist = session.query(Blocklist).filter_by(ap_profile_id=actor_id.lower()).first()
                            if not blocklist:
                                user = find_actor_or_create_cached(actor_id, create_if_not_found=False)
                    if not community and not feed and not user and not blocklist:
                        aplog_type = {'Announce': APLOG_ANNOUNCE, 'Accept': APLOG_ACCEPT, 'Reject': APLOG_REJECT}[request_json['type']]
                        log_incoming_ap(id, aplog_type, APLOG_FAILURE, saved_json, 'Actor was not a user, feed or a community')
                        return
                    if community is not None and community.is_gone():   # interop C1 item 10: no undelete path
                        log_incoming_ap(id, APLOG_NOTYPE, APLOG_IGNORED, saved_json, GROUP_DELETED_MESSAGE)
                        return
                else:
                    # Interop C1 item 2: an Update of an actor refreshes a known actor; it never creates one. An Update
                    # of a bare URL may be one too (its object is fetched later), so its signer is not created either
                    update_object = request_json['object'] if request_json['type'] == 'Update' else None
                    actor_update = isinstance(update_object, str) or (isinstance(update_object, dict)
                                                                      and update_object.get('type') in ACTOR_UPDATE_TYPES)
                    actor = find_actor_or_create_cached(actor_id, create_if_not_found=not actor_update)
                    if actor is None and actor_update:
                        if find_actor_by_url(actor_id) is False:   # stored, but refused: banned, deleted or blocked
                            log_incoming_ap(id, APLOG_UPDATE, APLOG_FAILURE, saved_json,
                                            'Update from a banned, deleted or blocked actor')
                        else:
                            log_incoming_ap(id, APLOG_UPDATE, APLOG_IGNORED, saved_json,
                                            'Update from an unknown actor' if isinstance(update_object, str)
                                            else 'Update of an unknown actor')
                        return
                    if actor and isinstance(actor, User):
                        user = actor
                    elif actor and isinstance(actor, Community):  # Process a few activities from NodeBB and a.gup.pe
                        if actor.is_gone():   # interop C1 item 10: no undelete path, so nothing more from it is processed
                            log_incoming_ap(id, APLOG_NOTYPE, APLOG_IGNORED, saved_json, GROUP_DELETED_MESSAGE)
                            return
                        if request_json['type'] == 'Delete' and _id_of(request_json['object']).lower() == actor.profile_id():
                            delete_remote_group(actor, id, saved_json)   # interop C1 item 10: verified at the origin first
                            return
                        if request_json['type'] == 'Add' or request_json['type'] == 'Remove':
                            log_incoming_ap(id, APLOG_ADD, APLOG_IGNORED, saved_json, 'NodeBB Topic Management')
                            return
                        elif request_json['type'] == 'Update' and isinstance(request_json['object'], dict) and 'type' in request_json['object']:
                            if activity_is_type(request_json['object'], 'Group'):
                                community = actor  # process it same as Update/Group from Lemmy
                            elif activity_is_type(request_json['object'], 'OrderedCollection'):
                                log_incoming_ap(id, APLOG_ADD, APLOG_IGNORED, saved_json, 'Follower count update from a.gup.pe')
                                return
                            else:
                                log_incoming_ap(id, APLOG_NOTYPE, APLOG_FAILURE, saved_json, 'Unexpected Update activity from Group')
                                return
                        else:
                            log_incoming_ap(id, APLOG_NOTYPE, APLOG_FAILURE, saved_json, 'Unexpected activity from Group')
                            return
                    else:
                        log_incoming_ap(id, APLOG_NOTYPE, APLOG_FAILURE, saved_json, 'Actor was not a user or a community')
                        return

                # Announce: take care of inner objects that are just a URL (PeerTube, a.gup.pe), or find the user if the inner object is a dict
                if request_json['type'] == 'Announce':
                    if blocklist:
                        _process_blocklist_announce(request_json, blocklist, id, saved_json)
                        return
                    if twin := podcast_twin_user(community):   # D24 R2: a podcast's boost is a person's, not its community's
                        community, user = None, twin
                    if isinstance(request_json['object'], str):
                        # process_announce_of_uri logs its own outcome on every path
                        # (see its docstring), so there is nothing left to log here.
                        process_announce_of_uri(request_json, community, id, store_ap_json)
                        return
                    elif isinstance(request_json['object'], list):  # PieFed can Announce many objects at once, as long as they are all from the same community.
                        process_announced_objects(request_json, request_json['object'], id, saved_json, store_ap_json,
                                                  ld_signed)
                        return
                    elif 'type' in request_json['object'] and request_json['object']['type'] == 'OrderedCollection':
                        if not isinstance(request_json['object'].get('orderedItems'), list):
                            log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_FAILURE, saved_json, 'Announced OrderedCollection has no orderedItems list')
                            return
                        process_announced_objects(request_json, request_json['object']['orderedItems'], id, saved_json,
                                                  store_ap_json, ld_signed)
                        return
                    # D52's refusal stays ahead of the S4 check, so an object with neither actor nor id still logs it
                    if not feed and 'actor' not in request_json['object']:
                        log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_FAILURE, saved_json, 'Announce object has no actor')
                        return
                    # S4: an inner activity from another host is not trusted on the Group's signature alone, and one
                    # without a usable id is refused outright (R-INNERID). Checked before the inner actor is looked
                    # up, so a refused activity's actor is never fetched or stored.
                    # announce_verified: apply_delayed_delete re-dispatches an Announce this check already deferred.
                    if not announce_verified:
                        verified_inner, refusal = verify_announced_inner(request_json, community, ld_signed)
                        if refusal == ANNOUNCED_DELETE_DEFERRED:
                            delay = cross_origin_delete_delay()
                            apply_delayed_delete.apply_async(args=(request_json, store_ap_json, community.id),
                                                             countdown=delay)
                            log_incoming_ap(id, APLOG_DELETE, APLOG_PROCESSING, saved_json,
                                            f'Announced Delete by a moderator: applied after {delay} seconds '
                                            f'unless its home server deletes it first')
                            return
                        if verified_inner is None:
                            log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_FAILURE, saved_json, refusal)
                            return
                        request_json['object'] = verified_inner
                    if not feed:
                        user = find_actor_or_create_cached(request_json['object']['actor'])
                        if user and isinstance(user, User):
                            if user.banned:
                                log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_FAILURE, saved_json, f'{user.ap_id} is banned')
                                return
                        else:
                            log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_FAILURE, saved_json, 'Blocked or unfound user for Announce object actor ' + str(request_json['object']['actor']))
                            return
                    else:
                        user = None

                    # The gate only checked the outer activity; every arm below reads the inner one's id and type (D127)
                    if 'id' not in request_json['object'] or 'type' not in request_json['object']:
                        log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_FAILURE, saved_json, 'Announce object has no id or type')
                        return

                    # A feed's Announce leaves user and community None. Only Add/Remove act on the feed itself, and
                    # Create/Update refuse this case on their own; every other arm needs a user or community (D115).
                    # An Undo of the feed's own Add/Remove acts on the feed too (interop C1 item 3).
                    undoes_feed_change = request_json['object']['type'] == 'Undo' and \
                        isinstance(request_json['object'].get('object'), dict) and \
                        request_json['object']['object'].get('type') in ('Add', 'Remove')
                    if user is None and community is None and not undoes_feed_change and \
                            request_json['object']['type'] not in ('Add', 'Remove', 'Create', 'Update'):
                        log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_FAILURE, saved_json,
                                        f"{request_json['object']['type']} announced by a feed has no user or community")
                        return

                    # Now that we have the community and the user from an Announce, we can save repeating code by removing it
                    # core_activity is checked for its Type, but the original request_json is sometimes passed to any other functions
                    announced = True
                    core_activity = request_json['object']
                else:
                    announced = False
                    core_activity = request_json

                # Follow: remote user wants to join/follow one of our users, communities, or feeds
                if core_activity['type'] == 'Follow':
                    target_ap_id = core_activity['object']
                    follow_id = core_activity['id']
                    target = find_actor_or_create_cached(target_ap_id)
                    if not target:
                        log_incoming_ap(id, APLOG_FOLLOW, APLOG_FAILURE, saved_json, 'Could not find target of Follow')
                        return
                    if isinstance(target, (Community, Feed)) and not target.is_local():
                        # its own server answers it: no domain of ours names the Accept, nor holds the key
                        log_incoming_ap(id, APLOG_FOLLOW, APLOG_FAILURE, saved_json, 'Follow of another server\'s actor')
                        return
                    if isinstance(target, Community):
                        community = target
                        reject_follow = False
                        if community.local_only:
                            log_incoming_ap(id, APLOG_FOLLOW, APLOG_FAILURE, saved_json, 'Local only cannot be followed by remote users')
                            reject_follow = True
                        else:
                            # check if user is banned from this community
                            user_banned = user_banned_from_community(user.id, community.id)  # D995
                            if user_banned:
                                log_incoming_ap(id, APLOG_FOLLOW, APLOG_FAILURE, saved_json, 'Remote user has been banned')
                                reject_follow = True
                        if reject_follow:
                            # send reject message to deny the follow
                            reject = {"@context": default_context(), "actor": community.public_url(),
                                      "to": [user.public_url()],
                                      "object": {"actor": user.public_url(), "to": None, "object": community.public_url(),
                                                 "type": "Follow", "id": follow_id},
                                      "type": "Reject",
                                      "id": activity_id('reject', community, gibberish(32))}
                            send_post_request(follow_answer_inbox(user), reject, community.private_key, f"{community.public_url()}#main-key")
                        else:
                            existing_member = session.query(CommunityMember).filter_by(user_id=user.id, community_id=community.id).first()
                            if not existing_member:
                                member = CommunityMember(user_id=user.id, community_id=community.id)
                                session.add(member)
                                community.subscriptions_count += 1
                                community.last_active = utcnow()
                                user.last_seen = utcnow()
                                session.commit()
                                cache.delete_memoized(community_membership, user, community)
                                community.invalidate_following_instances()
                                mark_accepted(core_activity, announced)   # R-UNDORELEASE: an Undo may release it
                            # send accept message to acknowledge the follow - again, if they are already a member, as
                            # a peer that lost our Accept retries the Follow (D66, owner ruling)
                            accept = {"@context": default_context(), "actor": community.public_url(),
                                      "to": [user.public_url()],
                                      "object": {"actor": user.public_url(), "to": None,
                                                 "object": community.public_url(), "type": "Follow", "id": follow_id},
                                      "type": "Accept",
                                      "id": activity_id('accept', community, gibberish(32))}
                            send_post_request(follow_answer_inbox(user), accept, community.private_key, f"{community.public_url()}#main-key")
                            log_incoming_ap(id, APLOG_FOLLOW, APLOG_SUCCESS, saved_json,
                                            'Already a member, Accept re-sent' if existing_member else None)
                        return
                    elif isinstance(target, Feed):
                        feed = target
                        if feed_local_only(feed):
                            # it does not exist to other servers: no Accept, and no Reject either, which would tell
                            # that it does (task 7)
                            log_incoming_ap(id, APLOG_FOLLOW, APLOG_FAILURE, saved_json,
                                            'Local only cannot be followed by remote users')
                            return
                        if not feed.public:
                            # no Reject: a Follow of a feed nobody holds gets no answer, so one would tell that a
                            # private feed exists (task 7, review M1)
                            log_incoming_ap(id, APLOG_FOLLOW, APLOG_FAILURE, saved_json, 'Feed is not public')
                            return
                        already_member = feed_membership(user, feed) == SUBSCRIPTION_MEMBER
                        if not already_member:
                            member = FeedMember(user_id=user.id, feed_id=feed.id)
                            session.add(member)
                            feed.subscriptions_count += 1
                            session.commit()
                            cache.delete_memoized(feed_membership, user, feed)
                            mark_accepted(core_activity, announced)   # R-UNDORELEASE
                        # send accept message to acknowledge the follow - again for an existing member (D66)
                        accept = {"@context": default_context(), "actor": feed.public_url(),
                                  "to": [user.public_url()],
                                  "object": {"actor": user.public_url(), "to": None, "object": feed.public_url(),
                                             "type": "Follow", "id": follow_id},
                                  "type": "Accept",
                                  "id": activity_id('accept', feed, gibberish(32))}
                        with acting_for(owner_domain(feed)):   # the feed's domain answers, whichever host the Follow came in on
                            send_post_request(follow_answer_inbox(user), accept, feed.private_key,
                                              f"{feed.public_url()}#main-key")
                        log_incoming_ap(id, APLOG_FOLLOW, APLOG_SUCCESS, saved_json,
                                        'Already a member, Accept re-sent' if already_member else None)
                        return
                    elif isinstance(target, Blocklist):
                        blocklist = target
                        if not blocklist.is_local():
                            log_incoming_ap(id, APLOG_FOLLOW, APLOG_FAILURE, saved_json, 'Follow request for remote blocklist received')
                            return
                        existing_member = session.query(BlocklistMember).filter_by(user_id=user.id, blocklist_id=blocklist.id).first()
                        if not existing_member:
                            session.add(BlocklistMember(user_id=user.id, blocklist_id=blocklist.id))
                            blocklist.subscriptions_count = (blocklist.subscriptions_count or 0) + 1
                            session.commit()
                            cache.delete_memoized(blocklist_membership, user, blocklist)
                        # send accept message to acknowledge the follow (also if they were already a member - maybe our previous Accept got lost)
                        accept = {"@context": default_context(), "actor": blocklist.public_url(),
                                  "to": [user.public_url()],
                                  "object": {"actor": user.public_url(), "to": None, "object": blocklist.public_url(),
                                             "type": "Follow", "id": follow_id},
                                  "type": "Accept",
                                  # the Blocklist actor's own domain, the default one, which alone names blocklists
                                  "id": activity_id('accept', primary_domain(), gibberish(32))}
                        send_post_request(follow_answer_inbox(user), accept, blocklist.private_key, f"{blocklist.public_url()}#main-key")
                        log_incoming_ap(id, APLOG_FOLLOW, APLOG_SUCCESS, saved_json)
                        return
                    elif isinstance(target, User):
                        local_user = target
                        remote_user = user
                        if not local_user.is_local():
                            log_incoming_ap(id, APLOG_FOLLOW, APLOG_FAILURE, saved_json,
                                            'Follow request for remote user received')
                            return
                        if local_user.has_blocked_user(remote_user.id) or local_user.has_blocked_instance(remote_user.instance_id) or instance_banned(remote_user.instance.domain):
                            log_incoming_ap(id, APLOG_FOLLOW, APLOG_FAILURE, saved_json, 'Attempt to follow denied due to block')
                            return
                        existing_follower = session.query(UserFollower).filter_by(local_user_id=local_user.id,
                                                                         remote_user_id=remote_user.id, is_inward=True).first()
                        if not existing_follower:
                            auto_accept = local_user.ap_manually_approves_followers is False
                            new_follower = UserFollower(local_user_id=local_user.id, remote_user_id=remote_user.id,
                                                        is_accepted=auto_accept if auto_accept else None, is_inward=True)
                            if not local_user.ap_followers_url:
                                local_user.ap_followers_url = local_user.public_url() + '/followers'
                            session.add(new_follower)
                            session.commit()
                            mark_accepted(core_activity, announced)   # R-UNDORELEASE
                            if auto_accept:
                                accept = {"@context": default_context(), "actor": local_user.public_url(),
                                          "to": [remote_user.public_url()],
                                          "object": {"actor": remote_user.public_url(), "to": None,
                                                     "object": local_user.public_url(), "type": "Follow", "id": follow_id},
                                          "type": "Accept",
                                          "id": activity_id('accept', local_user, gibberish(32))}
                                send_post_request(follow_answer_inbox(remote_user), accept, local_user.private_key,
                                                  f"{local_user.public_url()}#main-key")

                                targets_data = {'gen': '0',
                                                'author_id': remote_user.id,
                                                'author_user_name': remote_user.stored_link()}
                                new_notification = Notification(title=_('You have a new follower'),
                                                                url=f"/user/{remote_user.id}",
                                                                user_id=local_user.id, author_id=remote_user.id,
                                                                notif_type=NOTIF_FOLLOW,
                                                                subtype='new_follower',
                                                                targets=targets_data)
                            else:
                                targets_data = {'gen': '0',
                                                'author_id': remote_user.id,
                                                'author_user_name': remote_user.stored_link()}
                                new_notification = Notification(title=_('Someone is requesting to follow you'),
                                                                url="/user/follow_requests",
                                                                user_id=local_user.id, author_id=remote_user.id,
                                                                notif_type=NOTIF_FOLLOW_REQUEST,
                                                                subtype='new_follower',
                                                                targets=targets_data)
                            db.session.add(new_notification)
                            local_user.unread_notifications += 1
                            db.session.commit()

                            log_incoming_ap(id, APLOG_FOLLOW, APLOG_SUCCESS, saved_json)
                        elif existing_follower.is_accepted:
                            # D66 (owner ruling): a peer that lost our Accept retries the Follow, so send it again
                            accept = {"@context": default_context(), "actor": local_user.public_url(),
                                      "to": [remote_user.public_url()],
                                      "object": {"actor": remote_user.public_url(), "to": None,
                                                 "object": local_user.public_url(), "type": "Follow", "id": follow_id},
                                      "type": "Accept",
                                      "id": activity_id('accept', local_user, gibberish(32))}
                            send_post_request(follow_answer_inbox(remote_user), accept, local_user.private_key,
                                              f"{local_user.public_url()}#main-key")
                            log_incoming_ap(id, APLOG_FOLLOW, APLOG_SUCCESS, saved_json, 'Already following, Accept re-sent')
                        elif existing_follower.is_accepted is None:
                            log_incoming_ap(id, APLOG_FOLLOW, APLOG_IGNORED, saved_json, 'Follow is still awaiting approval')
                        else:
                            log_incoming_ap(id, APLOG_FOLLOW, APLOG_IGNORED, saved_json, 'Follow was rejected')
                    return

                # Accept: remote server is accepting our previous follow request
                if core_activity['type'] == 'Accept':
                    ours, sync_row = instance_actor_answer(core_activity, actor_id)   # D24 proactive sync
                    if ours:
                        if sync_row is None:
                            log_incoming_ap(id, APLOG_ACCEPT, APLOG_IGNORED, saved_json,
                                            'Accept of an instance actor Follow this server does not hold')
                        else:
                            record_answer(sync_row, SYNC_ACCEPTED)
                            log_incoming_ap(id, APLOG_ACCEPT, APLOG_SUCCESS, saved_json)
                        return
                    requestor_user = None   # NB we have two user variables in play - user and requestor_user! requestor_user is the one two made the follow request originally while user is the one who sent the Accept
                    if isinstance(core_activity['object'], str):  # a.gup.pe accepts using a string with the ID of the follow request
                        requestor_user = _follow_request_sender(session, core_activity['object'])
                    elif not isinstance(core_activity['object'], dict) or 'type' not in core_activity['object']:
                        log_incoming_ap(id, APLOG_ACCEPT, APLOG_FAILURE, saved_json, 'Accept object is not an activity with a type')
                        return
                    elif core_activity['object']['type'] == 'Follow':
                        requestor_user = find_actor_or_create_cached(core_activity['object']['actor'])
                        if requestor_user and requestor_user.banned:
                            log_incoming_ap(id, APLOG_ACCEPT, APLOG_FAILURE, saved_json, f'{requestor_user.ap_id} is banned')
                            return
                    if not requestor_user:
                        log_incoming_ap(id, APLOG_ACCEPT, APLOG_FAILURE, saved_json, 'Could not find recipient of Accept')
                        return

                    if person_followed := podcast_person_follow_target(community, requestor_user):  # D24 R2
                        community, user = None, person_followed
                    if community:
                        join_request = session.query(CommunityJoinRequest).filter_by(user_id=requestor_user.id, community_id=community.id).first()
                        if join_request:
                            try:
                                existing_membership = session.query(CommunityMember).filter_by(user_id=join_request.user_id,
                                                                                      community_id=join_request.community_id).first()
                                if not existing_membership:
                                    # check if the join request was a result of a feed join
                                    joined_via_feed = join_request.joined_via_feed
                                    member = CommunityMember(user_id=join_request.user_id,
                                                             community_id=join_request.community_id,
                                                             joined_via_feed=joined_via_feed)
                                    session.add(member)
                                    if db.session.get(User, join_request.user_id).bot is False:
                                        community.subscriptions_count += 1
                                    community.last_active = utcnow()
                                    session.commit()
                                    cache.delete_memoized(community_membership, requestor_user, community)
                                log_incoming_ap(id, APLOG_ACCEPT, APLOG_SUCCESS, saved_json)
                            except IntegrityError:
                                session.rollback()
                                # Membership already exists, just log success and continue
                                log_incoming_ap(id, APLOG_ACCEPT, APLOG_SUCCESS, saved_json, "Membership already exists")
                        else:
                            log_incoming_ap(id, APLOG_ACCEPT, APLOG_IGNORED, saved_json, ACCEPT_OF_NO_REQUEST)
                    elif feed:
                        join_request = session.query(FeedJoinRequest).filter_by(user_id=requestor_user.id, feed_id=feed.id).first()
                        if join_request:
                            existing_membership = session.query(FeedMember).filter_by(user_id=join_request.user_id,
                                                                             feed_id=join_request.feed_id).first()
                            if not existing_membership:
                                member = FeedMember(user_id=join_request.user_id, feed_id=join_request.feed_id)
                                session.add(member)
                                feed.subscriptions_count += 1
                                session.commit()
                                cache.delete_memoized(feed_membership, requestor_user, feed)
                            log_incoming_ap(id, APLOG_ACCEPT, APLOG_SUCCESS, saved_json)
                        else:
                            log_incoming_ap(id, APLOG_ACCEPT, APLOG_IGNORED, saved_json, ACCEPT_OF_NO_REQUEST)
                    elif blocklist:
                        # BlocklistMember was already created when the user subscribed, so the join request can be dropped
                        session.query(BlocklistJoinRequest).filter_by(user_id=requestor_user.id, blocklist_id=blocklist.id).delete()
                        session.commit()
                        cache.delete_memoized(blocklist_membership, requestor_user, blocklist)
                        log_incoming_ap(id, APLOG_ACCEPT, APLOG_SUCCESS, saved_json)
                    elif user:
                        join_request = session.query(UserFollowRequest).filter_by(user_id=requestor_user.id,
                                                                                  follow_id=user.id).first()
                        if join_request:
                            existing_follow = session.query(UserFollower).filter_by(local_user_id=join_request.user_id,
                                                                                    remote_user_id=join_request.follow_id,
                                                                                    is_inward=False).first()
                            if not existing_follow:
                                member = UserFollower(local_user_id=join_request.user_id,
                                                      remote_user_id=join_request.follow_id,
                                                      is_inward=False, is_accepted=True)
                                session.add(member)
                            else:
                                existing_follow.is_accepted = True
                            requestor_user.num_following += 1
                            session.commit()
                            log_incoming_ap(id, APLOG_ACCEPT, APLOG_SUCCESS, saved_json)
                        else:
                            log_incoming_ap(id, APLOG_ACCEPT, APLOG_IGNORED, saved_json, ACCEPT_OF_NO_REQUEST)
                    return

                # Reject: remote server is rejecting our previous follow request
                if core_activity['type'] == 'Reject':
                    ours, sync_row = instance_actor_answer(core_activity, actor_id)   # D24 proactive sync
                    if ours:
                        if sync_row is None:
                            log_incoming_ap(id, APLOG_REJECT, APLOG_IGNORED, saved_json,
                                            'Reject of an instance actor Follow this server does not hold')
                        else:
                            record_answer(sync_row, SYNC_REJECTED)
                            log_incoming_ap(id, APLOG_REJECT, APLOG_SUCCESS, saved_json)
                        return
                    requestor_user = None
                    if isinstance(core_activity['object'], str):  # a.gup.pe rejects using a string with the ID of the follow request, as it accepts
                        requestor_user = _follow_request_sender(session, core_activity['object'])
                        if not requestor_user:
                            log_incoming_ap(id, APLOG_REJECT, APLOG_FAILURE, saved_json, 'Could not find recipient of Reject')
                            return
                    elif not isinstance(core_activity['object'], dict) or 'type' not in core_activity['object']:
                        log_incoming_ap(id, APLOG_REJECT, APLOG_FAILURE, saved_json, 'Reject object is not an activity with a type')
                        return
                    elif core_activity['object']['type'] == 'Follow':
                        requestor_user = find_actor_or_create_cached(core_activity['object']['actor'])
                        if not requestor_user:
                            log_incoming_ap(id, APLOG_REJECT, APLOG_FAILURE, saved_json, 'Could not find recipient of Reject')
                            return
                    else:
                        log_incoming_ap(id, APLOG_REJECT, APLOG_IGNORED, saved_json, 'Reject of an object that is not a Follow')
                        return

                    if person_followed := podcast_person_follow_target(community, requestor_user):  # D24 R2
                        community, user = None, person_followed
                    if requestor_user:
                        if community:
                            join_request = session.query(CommunityJoinRequest).filter_by(user_id=requestor_user.id,
                                                                                community_id=community.id).first()
                            if join_request:
                                session.delete(join_request)
                            existing_membership = session.query(CommunityMember).filter_by(user_id=requestor_user.id,
                                                                                  community_id=community.id).first()
                            if existing_membership:
                                session.delete(existing_membership)
                                cache.delete_memoized(community_membership, requestor_user, community)
                            session.commit()
                            log_incoming_ap(id, APLOG_REJECT, APLOG_SUCCESS, saved_json)
                        elif feed:
                            join_request = session.query(FeedJoinRequest).filter_by(user_id=requestor_user.id, feed_id=feed.id).first()
                            if join_request:
                                session.delete(join_request)
                            existing_membership = session.query(FeedMember).filter_by(user_id=requestor_user.id, feed_id=feed.id).first()
                            if existing_membership:
                                session.delete(existing_membership)
                                cache.delete_memoized(feed_membership, requestor_user, feed)
                            session.commit()
                            log_incoming_ap(id, APLOG_REJECT, APLOG_SUCCESS, saved_json)
                        elif blocklist:
                            session.query(BlocklistJoinRequest).filter_by(user_id=requestor_user.id, blocklist_id=blocklist.id).delete()
                            existing_membership = session.query(BlocklistMember).filter_by(user_id=requestor_user.id, blocklist_id=blocklist.id).first()
                            if existing_membership:
                                session.delete(existing_membership)
                                blocklist.subscriptions_count = max((blocklist.subscriptions_count or 1) - 1, 0)
                            session.commit()

                            shared_blocklist.unapply_blocklist_from_user(blocklist.id, requestor_user.id)
                            cache.delete_memoized(blocklist_membership, requestor_user, blocklist)
                            log_incoming_ap(id, APLOG_REJECT, APLOG_SUCCESS, saved_json)
                        elif user:
                            join_request = session.query(UserFollowRequest).filter_by(user_id=requestor_user.id,
                                                                                      follow_id=user.id).first()
                            if join_request:
                                existing_follow = session.query(UserFollower).filter_by(local_user_id=join_request.user_id,
                                                                                        remote_user_id=join_request.follow_id,
                                                                                        is_inward=False).first()
                                if existing_follow:
                                    if existing_follow.is_accepted:  # only an accepted follow was counted
                                        requestor_user.num_following -= 1
                                    existing_follow.is_accepted = False
                                session.delete(join_request)
                                session.commit()
                                log_incoming_ap(id, APLOG_REJECT, APLOG_SUCCESS, saved_json)
                            else:
                                log_incoming_ap(id, APLOG_REJECT, APLOG_IGNORED, saved_json, 'No follow request to reject')
                    return

                # Create is new content. Update is often an edit, but Updates from Lemmy can also be new content
                if core_activity['type'] == 'Create' or core_activity['type'] == 'Update':
                    if isinstance(core_activity['object'], str):
                        # change core_activity['object'] from str to dict, then process normally
                        core_activity, unverified_reason = verify_object_from_source(core_activity)
                        if not core_activity:
                            log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json,
                                            f'Could not verify unsigned request from source: {unverified_reason}')
                            return
                        # interop C1 item 8: the fetched object may carry an array type. In place, so that
                        # request_json, which is core_activity unless announced, sees it too
                        fetched = normalise_activity_types({'object': core_activity['object']})
                        if fetched is None:
                            log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json, NO_STRING_TYPE_MESSAGE)
                            return
                        core_activity['object'] = fetched['object']

                    if user is None and community is None:
                        # An Announce whose outer actor resolved to a Feed leaves both
                        # `user` and `community` unset (see the preamble: routes.py:862-924)
                        # while `announced` is True, so NOTHING in this arm -- including the
                        # ChatMessage branch immediately below, not just the branches further
                        # down -- can be trusted to have anything to dereference. Refuse before
                        # any of them run, rather than let a `None.attribute` crash
                        # (ChatMessage's `process_chat`, Group's `community.is_local()`, the
                        # poll vote's `user.id`, process_new_content's `user.user_name`) or
                        # silently hand two `None`s further downstream.
                        log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json,
                                        'Cannot process Create/Update: no user or community resolved')
                        return
                    if core_activity['type'] == 'Update' and core_activity['object'].get('type') in ACTOR_UPDATE_TYPES:
                        if announced:   # the Group signed the Announce, not the actor the document describes
                            log_incoming_ap(id, APLOG_UPDATE, APLOG_FAILURE, saved_json,
                                            'Announced actor Update refused: only the actor itself may send it')
                        else:
                            process_actor_update(user, core_activity['object'], id, saved_json)
                        return
                    if core_activity['object']['type'] == 'ChatMessage':
                        process_chat(user, store_ap_json, core_activity, session)
                        return
                    else:
                        if (core_activity['object']['type'] == 'Note' and 'name' in core_activity['object'] and  # Poll Votes
                                'inReplyTo' in core_activity['object'] and 'attributedTo' in core_activity['object'] and
                                not 'published' in core_activity['object']):
                            if instance_banned(user.instance.domain):  # as process_poll_vote does
                                log_incoming_ap(id, APLOG_CREATE, APLOG_IGNORED, saved_json, 'Cannot rate this')
                                return
                            post_being_replied_to =Post.get_by_ap_id(core_activity['object']['inReplyTo'])
                            poll_data = session.get(Poll, post_being_replied_to.id) if post_being_replied_to else None
                            # D116 (owner ruling): a vote-shaped Note that matches no poll falls through to be
                            # processed as ordinary content
                            if poll_data:
                                if not can_create_post_reply(user, post_being_replied_to.community):  # PERM-2
                                    log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json,
                                                    'Not allowed to vote in this poll')
                                    return
                                choice = session.query(PollChoice).filter_by(post_id=post_being_replied_to.id,
                                                                    choice_text=core_activity['object']['name']).first()
                                if choice:
                                    poll_data.vote_for_choice(choice.id, user.id)
                                    log_incoming_ap(id, APLOG_CREATE, APLOG_SUCCESS, saved_json)
                                    if post_being_replied_to.author.is_local():
                                        post_being_replied_to.edited_at = utcnow()
                                        session.commit()
                                        task_selector('edit_post', post_id=post_being_replied_to.id)
                                else:
                                    log_incoming_ap(id, APLOG_CREATE, APLOG_IGNORED, saved_json,
                                                    'Poll vote for an unknown choice')
                                return
                        if not announced and not community:
                            community = find_community(request_json, author=user)  # D24 R2: the signed sender
                            if not community:
                                if process_chat(user, store_ap_json, core_activity, session):
                                    return
                            if not ensure_domains_match(core_activity['object']):
                                log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json, 'Domains do not match')
                                return
                            if community and community.local_only:
                                log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json, 'Remote Create in local_only community')
                                return

                        object_type = core_activity['object']['type']
                        if object_type in NEW_CONTENT_TYPES:  # create or update a post (C4)
                            process_new_content(user, community, store_ap_json, request_json, announced)
                            return
                        elif object_type == 'Group' and core_activity['type'] == 'Update':  # update community/category info
                            # Interop C1 item 2: the document must describe the community this activity is for, and a
                            # remote Group's document comes only from the Group (it announced this, or sent it itself)
                            if not names_actor(core_activity['object'].get('id'), community):
                                log_incoming_ap(id, APLOG_UPDATE, APLOG_FAILURE, saved_json, 'Update of another Group refused')
                            elif community.is_local() and not community.is_moderator(user):
                                log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json, 'Comm edit by non-moderator')
                            elif not community.is_local() and not announced and user is not None:
                                log_incoming_ap(id, APLOG_UPDATE, APLOG_FAILURE, saved_json,
                                                'Update of a remote Group not sent by the Group')
                            elif community.is_local():
                                # Final review M1: the relay carries our own actor document as the guard left it,
                                # never the moderator's raw fields, so the update is applied first, here
                                refresh_community_profile_task(community.id, core_activity['object'])
                                community = db.session.get(Community, community.id, populate_existing=True)
                                log_incoming_ap(id, APLOG_UPDATE, APLOG_SUCCESS, saved_json)
                                # R3 fix 2: our own Update, so none of the moderator's top-level fields (id, addressing,
                                # an LD signature over a document we no longer send) go out under our signature
                                announce_activity_to_followers(community, user, {
                                    'id': activity_id('update', community),
                                    'type': 'Update',
                                    'actor': community.public_url(),
                                    'object': community_actor_data(community),
                                    'to': ['https://www.w3.org/ns/activitystreams#Public'],
                                    'cc': [f'{community.public_url()}/followers'],
                                    'audience': community.public_url()})
                            else:
                                refresh_community_profile(community.id, core_activity['object'])
                                log_incoming_ap(id, APLOG_UPDATE, APLOG_SUCCESS, saved_json)
                        else:
                            log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json, f'Unacceptable type (create): {object_type}')
                    return

                if core_activity['type'] == 'Delete':
                    # check if its a feed being deleted
                    if isinstance(core_activity['object'], dict) and core_activity['object'].get('type') == 'Feed':
                        # find the user in the traffic
                        user = find_actor_or_create_cached(actor_id)
                        # find the feed
                        feed = session.query(Feed).filter_by(ap_public_url=core_activity['object']['id']).first()

                        if not user:
                            log_incoming_ap(id, APLOG_DELETE, APLOG_FAILURE, saved_json,
                                            'Delete rejected, could not find the sender.')
                            return
                        if not feed:
                            log_incoming_ap(id, APLOG_DELETE, APLOG_FAILURE, saved_json,
                                            f"Delete: cannot find {core_activity['object']['id']}")
                            return

                        # make sure the user sending the delete owns the feed
                        if feed and not user.id == feed.user_id:
                            log_incoming_ap(id, APLOG_DELETE, APLOG_FAILURE, saved_json, 'Delete rejected, request came from non-owner.')
                            return

                        # find the feeditems and remove them
                        feed_items = session.query(FeedItem).filter_by(feed_id=feed.id).all()
                        for fi in feed_items:
                            session.delete(fi)
                        # find the feedmembers and remove them
                        feed_members = session.query(FeedMember).filter_by(feed_id=feed.id).all()
                        for fm in feed_members:
                            session.delete(fm)
                        # find any feedjoinrequests and remove them
                        feed_join_requests = session.query(FeedJoinRequest).filter_by(feed_id=feed.id).all()
                        for fjr in feed_join_requests:
                            session.delete(fjr)
                        # finally remove the feed itself, flushing first so the rows above go before it, in one commit
                        session.flush()
                        session.delete(feed)
                        session.commit()
                        log_incoming_ap(id, APLOG_DELETE, APLOG_SUCCESS, saved_json, f"Delete: Feed {core_activity['object']['id']} deleted")
                        return
                    elif isinstance(core_activity['object'], dict) and core_activity['object'].get('type') == 'Blocklist':
                        blocklist_ap_id = _id_of(core_activity['object'])
                        blocklist = session.query(Blocklist).filter_by(ap_profile_id=blocklist_ap_id.lower()).first() \
                            if blocklist_ap_id else None
                        if blocklist is None:
                            log_incoming_ap(id, APLOG_DELETE, APLOG_IGNORED, saved_json, f"Delete: cannot find {blocklist_ap_id}")
                            return
                        # an Announced Delete's inner actor is unverified, so only the owner's own Delete counts
                        if announced or blocklist.is_local() or user is None or user.id != blocklist.user_id:
                            log_incoming_ap(id, APLOG_DELETE, APLOG_FAILURE, saved_json, 'Delete rejected, request came from non-owner.')
                            return

                        shared_blocklist.remove_blocklist_locally(blocklist)
                        log_incoming_ap(id, APLOG_DELETE, APLOG_SUCCESS, saved_json, f"Delete: Blocklist {blocklist_ap_id} deleted")
                        return
                    elif isinstance(core_activity['object'], str):
                        ap_id = core_activity['object']  # lemmy
                    elif isinstance(core_activity['object'], dict) and 'id' in core_activity['object']:
                        ap_id = core_activity['object']['id']  # kbin
                    else:
                        log_incoming_ap(id, APLOG_DELETE, APLOG_FAILURE, saved_json, 'Delete object has no id')
                        return
                    # interop C1 item 10 (Amendment A): a Group's moderator or an admin of its host may delete it too
                    # (Lemmy's shape); the Group's own Delete is handled in the Community-actor branch above. Only the
                    # Group the Delete names is looked up, and authority is asked of that Group alone
                    target_group = session.query(Community).filter_by(ap_profile_id=_id_of(ap_id).lower()).first()
                    if target_group is not None:
                        if target_group.is_gone():
                            log_incoming_ap(id, APLOG_DELETE, APLOG_IGNORED, saved_json, GROUP_DELETED_MESSAGE)
                        elif announced and (community is None or community.id != target_group.id):
                            # only the Group relays a Delete of itself; a same-host Announce skips the S4 check
                            log_incoming_ap(id, APLOG_DELETE, APLOG_FAILURE, saved_json, ANNOUNCED_GROUP_DELETE_REFUSED)
                        elif may_delete_group(user.ap_profile_id, target_group):
                            delete_remote_group(target_group, id, saved_json)   # still verified at the origin
                        else:
                            log_incoming_ap(id, APLOG_DELETE, APLOG_FAILURE, saved_json, 'Delete of a Group is '
                                            'accepted only from the Group, its moderators or an admin of its host')
                        return
                    to_delete = find_liked_object(ap_id)  # Just for Posts and Replies (User deletes go through process_delete_request())

                    if to_delete:  # Deleting content. User self-deletes are handled in process_delete_request()
                        if to_delete.deleted:
                            log_incoming_ap(id, APLOG_DELETE, APLOG_IGNORED, saved_json,
                                            'Activity about local content which is already deleted')
                        else:
                            # v1.9.3 refuses every Delete Announced by another community. Not taken: verify_announced_inner
                            # has refetched such an inner Delete from its origin, which answered 404 or 410 (a Delete of an
                            # object it still serves was refused there), so the Delete is the origin's own
                            reason = core_activity['summary'] if 'summary' in core_activity else ''
                            # A followers-only object's Create was never relayed (process_new_content), so no
                            # community follower holds it and its Delete has no one to reach there either.
                            if delete_post_or_comment(user, to_delete, store_ap_json, request_json, reason) \
                                    and not announced and to_delete.visibility in OPEN_VISIBILITIES:
                                announce_activity_to_followers(to_delete.community, user, request_json)
                    elif not announced:
                        # no content found. check if it was a PM
                        updated_message = session.query(ChatMessage).filter_by(ap_id=ap_id, sender_id=user.id).first()
                        if updated_message:
                            updated_message.read = True
                            updated_message.deleted = True
                            session.commit()
                            log_incoming_ap(id, APLOG_DELETE, APLOG_SUCCESS, saved_json,
                                            f"Delete: PM {ap_id} deleted")
                        else:
                            log_incoming_ap(id, APLOG_DELETE, APLOG_IGNORED, saved_json, f"Delete: cannot find {ap_id}")
                    else:   # contracts §6: an Announced Delete of what is not here (Mbin relays an account's) was silent
                        log_incoming_ap(id, APLOG_DELETE, APLOG_IGNORED, saved_json, f"Delete: cannot find {ap_id}")
                    return

                if core_activity['type'] == 'Like' or core_activity['type'] == 'EmojiReact':  # Upvote
                    process_upvote(user, store_ap_json, request_json, announced)
                    return

                if core_activity['type'] == 'Dislike':  # Downvote
                    process_downvote(user, store_ap_json, request_json, announced)
                    return

                if core_activity['type'] == 'PollVote': # Vote in a poll
                    process_poll_vote(user, store_ap_json, request_json, announced)
                    return

                if core_activity['type'] == 'ChooseAnswer': # Set the answer to a question
                    process_question_answer(user, store_ap_json, request_json, announced)
                    return

                if core_activity['type'] == 'Flag':  # Reported content
                    reported = find_reported_object(core_activity['object'])
                    if reported:
                        # D1401. `process_report` says whether it recorded anything.
                        # `find_reported_object` resolves the flagged id through
                        # `find_actor_or_create`, which answers a Community or a Feed
                        # as readily as a User -- and `process_report`'s Community and
                        # Conversation arms are unimplemented, while a Feed matches no
                        # arm at all. This logged APLOG_SUCCESS for all of them, so a
                        # report that reached no admin's queue and produced no
                        # notification was recorded in the log as having worked.
                        if process_report(user, reported, core_activity, session):
                            log_incoming_ap(id, APLOG_REPORT, APLOG_SUCCESS, saved_json)
                        else:
                            log_incoming_ap(id, APLOG_REPORT, APLOG_IGNORED, saved_json,
                                            f'Report of a {type(reported).__name__} is not recorded')
                        # D1401's other half. This read `reported.community` and
                        # `reported.author` unconditionally, and NEITHER exists on a
                        # User or a Community -- both of which `find_reported_object`
                        # returns:
                        #
                        #     User.community       AttributeError
                        #     User.author          AttributeError
                        #     Community.community  AttributeError
                        #
                        # So a peer reporting one of our USERS had the report recorded
                        # and committed by `process_report`, and then this line raised
                        # out of the inbox. The peer saw a 500 and retried, and every
                        # retry recorded the report again.
                        #
                        # A Flag is announced to a community's followers, so it is
                        # announceable only when it names content IN a community. A
                        # report about a user or a community has no such community and
                        # is not relayed -- the local record above is the whole of what
                        # this instance does with it.
                        if isinstance(reported, (Post, PostReply)) and reported.visibility in OPEN_VISIBILITIES:
                            announce_activity_to_followers(
                                reported.community, user, request_json, is_flag=True,
                                admin_instance_id=reported.author.instance_id)
                    else:
                        log_incoming_ap(id, APLOG_REPORT, APLOG_IGNORED, saved_json,
                                        'Report ignored due to missing content')
                    return

                if core_activity['type'] == 'Lock':  # Post or comment lock
                    mod = user
                    post = None
                    post_reply = None
                    if '/post/' in core_activity['object']:
                        post = Post.get_by_ap_id(core_activity['object'])
                        if post is None:  # NodeBB replies have /post/ in their ap_id
                            post_reply = PostReply.get_by_ap_id(core_activity['object'])
                    elif '/comment/' in core_activity['object']:
                        post_reply = PostReply.get_by_ap_id(core_activity['object'])
                    else:
                        post = Post.get_by_ap_id(core_activity['object'])
                        if post is None:
                            post_reply = PostReply.get_by_ap_id(core_activity['object'])
                    reason = core_activity['summary'] if 'summary' in core_activity else ''
                    if post:
                        # When Announced, the inner actor is unverified so only the post's own community can vouch for it
                        if announced and (community is None or post.community_id != community.id):
                            log_incoming_ap(id, APLOG_LOCK, APLOG_FAILURE, saved_json, 'Lock: Announced by a different community')
                        elif post.community.is_moderator(mod) or post.community.is_instance_admin(mod):
                            post.comments_enabled = False
                            session.commit()
                            add_to_modlog('lock_post', actor=mod, target_user=post.author, reason=reason,
                                          community=post.community, post=post,
                                          link_text=shorten_string(post.title), link=f'post/{post.id}')
                            log_incoming_ap(id, APLOG_LOCK, APLOG_SUCCESS, saved_json)
                            relay_moderation(post.community, mod, core_activity, announced)
                        else:
                            log_incoming_ap(id, APLOG_LOCK, APLOG_FAILURE, saved_json, 'Lock: Does not have permission')
                    elif post_reply:
                        if announced and (community is None or post_reply.community_id != community.id):
                            log_incoming_ap(id, APLOG_LOCK, APLOG_FAILURE, saved_json, 'Lock: Announced by a different community')
                        elif post_reply.community.is_moderator(mod) or post_reply.community.is_instance_admin(mod):
                            post_reply.replies_enabled = False
                            session.execute(text(
                                'update post_reply set replies_enabled = :replies_enabled where path @> ARRAY[:parent_id]'),
                                               {'parent_id': post_reply.id, 'replies_enabled': False})
                            session.commit()
                            add_to_modlog('lock_post_reply', actor=mod, target_user=post_reply.author, reason=reason,
                                          community=post_reply.community, reply=post_reply,
                                          link_text=shorten_string(post_reply.body), link=f'post/{post_reply.post_id}#comment_{post_reply.id}')
                            log_incoming_ap(id, APLOG_LOCK, APLOG_SUCCESS, saved_json)
                            relay_moderation(post_reply.community, mod, core_activity, announced)
                        else:
                            log_incoming_ap(id, APLOG_LOCK, APLOG_FAILURE, saved_json, 'Lock: Does not have permission')
                    else:
                        log_incoming_ap(id, APLOG_LOCK, APLOG_FAILURE, saved_json, 'Lock: post not found')
                    return

                if core_activity['type'] == 'Add':  # Add mods, sticky a post, or add a community to a feed
                    process_add(core_activity, user, community, feed, announced, id, saved_json, session)
                    return

                if core_activity['type'] == 'Remove':  # Remove mods, unsticky a post, or remove a community from a feed
                    process_remove(core_activity, user, community, feed, announced, id, saved_json, session)
                    return

                if core_activity['type'] == 'Move' and 'origin' not in core_activity:
                    # An account Move (Mastodon's migration): {actor: old, object: old, target: new}. PieFed's own post
                    # Move (app/shared/tasks/pages.py; Lemmy 0.19 sends none), below, always names an origin community;
                    # this one never does
                    if announced:   # only the account itself may say it moved
                        log_incoming_ap(id, APLOG_MOVE, APLOG_FAILURE, saved_json,
                                        'Announced account Move refused: only the account itself may send it')
                    else:
                        process_account_move(user, core_activity, id, saved_json)
                    return

                if core_activity['type'] == 'Move':
                    origin_community: Community = find_actor_or_create_cached(core_activity['origin'], community_only=True)
                    target_community = find_actor_or_create_cached(core_activity['target'], community_only=True)
                    post = Post.get_by_ap_id(core_activity['object'])
                    if post is None and origin_community and target_community:
                        # retrieve post from remote instance
                        post = resolve_remote_post_from_search(core_activity['object'].replace('/context', ''))
                    if origin_community and target_community and post:
                        if post.community_id != origin_community.id:
                            # R-MOVEBIND: the permission below is asked of the origin, so the origin must be where the
                            # post is -- else a moderator of any community could move any post
                            log_incoming_ap(id, APLOG_MOVE, APLOG_FAILURE, saved_json,
                                            'Move origin is not the post\'s community')
                        elif not is_open(post):
                            # Amendment B (S7.4): a followers-only post is never moved to a new audience
                            log_incoming_ap(id, APLOG_MOVE, APLOG_FAILURE, saved_json,
                                            'A followers-only post cannot be moved')
                        elif user.id == post.user_id or origin_community.is_moderator(user) or (origin_community.instance_id == user.instance_id and origin_community.is_instance_admin(user)):
                            post.move_to(target_community)
                            session.commit()

                            add_to_modlog('move_post', actor=user, target_user=post.author, reason='',
                                          community=target_community, post=post,
                                          link_text=shorten_string(post.title), link=f'post/{post.id}')
                            if origin_community.is_local():   # the post is open: refused above otherwise
                                announce_activity_to_followers(origin_community, user, request_json)
                            log_incoming_ap(id, APLOG_MOVE, APLOG_SUCCESS, saved_json,
                                            f'{user.user_name} moved post to {target_community.link()}')
                        else:
                            log_incoming_ap(id, APLOG_MOVE, APLOG_FAILURE, saved_json, 'Move attempt denied')
                if core_activity['type'] == 'Block':  # User Ban
                    """
                    Sent directly (not Announced) if a remote Admin is banning one of their own users from their site
                    (e.g. lemmy.ml is banning lemmy.ml/u/troll)

                    Also send directly if a remote Admin or Mod is banning one of our users from one of their communities
                    (e.g. lemmy.ml is banning piefed.social/u/troll from lemmy.ml/c/memes)

                    Is Announced if a remote Admin or Mod is banning a remote user from one of their communities (a remote user could also be one of our local users)
                    (e.g. lemmy.ml is banning piefed.social/u/troll or lemmy.world/u/troll from lemmy.ml/c/memes)

                    Same activity can be sent direct and Announced, but one will be filtered out when shared_inbox() checks for it as a duplicate

                    We currently don't receive a Block if a remote Admin is banning a user of a different instance from their site (it's hacked by all the relevant communities Announcing a community ban)
                    This may change in the future, so it's something to monitor
                    If / When this changes, the code below will need updating, and we'll have to do extra work
                    """
                    if not announced and store_ap_json:
                        core_activity['cc'] = []  # cut very long list of instances

                    blocked_ap_id = _id_of(core_activity['object']).lower()   # AS2: a URI or an embedded actor
                    if not blocked_ap_id:
                        log_incoming_ap(id, APLOG_USERBAN, APLOG_FAILURE, saved_json, 'Block object is not an actor ID')
                        return
                    blocker = user
                    already_banned = False
                    blocked = session.query(User).filter_by(ap_profile_id=blocked_ap_id).first()
                    if not blocked:
                        log_incoming_ap(id, APLOG_USERBAN, APLOG_IGNORED, saved_json, 'Does not exist here')
                        return
                    if blocked.banned:  # We may have already banned them - we don't want remote temp bans to over-ride our permanent bans
                        already_banned = True

                    remove_data = core_activity['removeData'] if 'removeData' in core_activity else False
                    if 'target' in core_activity:
                        target = core_activity['target']
                        if target.count('/') < 4:  # site ban
                            if not blocker.is_instance_admin():
                                log_incoming_ap(id, APLOG_USERBAN, APLOG_FAILURE, saved_json, 'Does not have permission')
                                return
                            if blocked.is_local():
                                ban_user(blocker, blocked, None, core_activity)
                                log_incoming_ap(id, APLOG_USERBAN, APLOG_MONITOR, request_json,
                                                'Remote Admin in banning one of our users from their site')
                                return
                            auto_ban = False
                            if blocked.instance_id != blocker.instance_id:
                                reason = shorten_string(core_activity['summary'], 255) if 'summary' in core_activity else ''
                                add_to_modlog('ban_user', actor=blocker, target_user=blocked, reason=reason,
                                              link_text=blocked.display_name(), link=f'u/{blocked.link()}',
                                              remove_data=core_activity.get('removeData'))
                                log_incoming_ap(id, APLOG_USERBAN, APLOG_MONITOR, request_json,
                                                'Remote Admin is banning a user of a different instance from their site')

                                # Auto ban - see /admin/user/auto_ban
                                accept_ban = False
                                if blocker.instance_id in get_setting('auto_ban_instances', []):
                                    if get_setting('auto_ban_instances_keywords', '').strip() == '':    # if no keywords specified, accept all bans
                                        accept_ban = True
                                    else:
                                        for kw in get_setting('auto_ban_instances_keywords', '').split('\n'):
                                            if kw.strip() != '' and kw.strip() in reason.lower():
                                                accept_ban = True
                                                break
                                if not accept_ban:
                                    return
                                auto_ban = True

                            if not already_banned:
                                # ban_user records the ban on an InstanceBan row; the account's own ban is set here
                                blocked.banned = True
                                blocked.banned_until = parse_ban_expiry(core_activity)   # None: permanent
                                ban_user(blocker, blocked, None, core_activity)
                                session.commit()

                            if auto_ban and not already_banned:
                                # Record which instance's ban triggered this, so a later Undo from that instance can reverse it
                                existing_ban = session.query(InstanceBan).filter_by(user_id=blocked.id,
                                                                                    instance_id=blocker.instance_id).first()
                                marker = existing_ban or InstanceBan(user_id=blocked.id, instance_id=blocker.instance_id)
                                marker.auto_ban = True
                                # the expiry as ban_user reads it: a raw string the column cannot take discarded the
                                # whole activity
                                marker.banned_until = parse_ban_expiry(core_activity)
                                if not existing_ban:
                                    session.add(marker)
                                session.commit()

                            if remove_data:
                                site_ban_remove_data(blocker.id, blocked)
                            log_incoming_ap(id, APLOG_USERBAN, APLOG_SUCCESS, saved_json)
                        else:  # community ban (community will already known if activity was Announced)
                            community = community if community else find_actor_or_create_cached(target, create_if_not_found=False,
                                                                                         community_only=True)
                            if not community:
                                log_incoming_ap(id, APLOG_USERBAN, APLOG_IGNORED, saved_json,
                                                'Blocked or unfound community')
                                return
                            if not community.is_moderator(blocker) and not community.is_instance_admin(blocker):
                                log_incoming_ap(id, APLOG_USERBAN, APLOG_FAILURE, saved_json, 'Does not have permission')
                                return

                            if remove_data:
                                community_ban_remove_data(blocker.id, community.id, blocked)
                            if not already_banned:
                                ban_user(blocker, blocked, community, core_activity)
                            log_incoming_ap(id, APLOG_USERBAN, APLOG_SUCCESS, saved_json)
                            relay_moderation(community, blocker, core_activity, announced)
                    else:  # Mastodon does not have a target when blocking, only object
                        if not blocker.has_blocked_user(blocked.id):
                            session.add(UserBlock(blocker_id=blocker.id, blocked_id=blocked.id))
                            session.commit()
                            log_incoming_ap(id, APLOG_USERBLOCK, APLOG_SUCCESS, saved_json)
                        else:
                            log_incoming_ap(id, APLOG_USERBLOCK, APLOG_IGNORED, saved_json, 'Already blocked')

                    return

                if core_activity['type'] == 'Undo':
                    if isinstance(core_activity['object'], str):
                        # AS2: the object may be the URI of the activity undone (audit F3). Resolved only to an
                        # activity this instance took from the Undo's own actor; anything else is refused below.
                        undone = resolve_undone(core_activity['object'], _id_of(core_activity.get('actor')))
                        if undone is None:
                            log_incoming_ap(id, APLOG_NOTYPE, APLOG_FAILURE, saved_json,
                                            'Undo names by id an activity of its actor this instance does not know')
                            return
                        core_activity['object'] = undone
                    if not isinstance(core_activity['object'], dict) or 'type' not in core_activity['object']:
                        log_incoming_ap(id, APLOG_NOTYPE, APLOG_FAILURE, saved_json, 'Undo object is not an activity with a type')
                        return
                    if core_activity['object']['type'] == 'Follow':  # Unsubscribe from a community or user
                        target_ap_id = core_activity['object']['object']
                        target = find_actor_or_create_cached(target_ap_id)
                        if isinstance(target, Community):
                            community = target
                            member = session.query(CommunityMember).filter_by(user_id=user.id, community_id=community.id).first()
                            join_request = session.query(CommunityJoinRequest).filter_by(user_id=user.id,
                                                                                community_id=community.id).first()
                            if member:
                                session.delete(member)
                                # Only decrement subscriptions_count for local users (ap_id == None)
                                if user.ap_id is None:
                                    community.subscriptions_count -= 1
                                # Only decrement total_subscriptions_count for local communities
                                if community.is_local():
                                    community.total_subscriptions_count -= 1
                                community.last_active = utcnow()
                                user.last_seen = utcnow()
                            if join_request:
                                session.delete(join_request)
                            session.commit()
                            cache.delete_memoized(community_membership, user, community)
                            if member or join_request:   # R-UNDORELEASE: a re-sent Follow may reuse the id
                                _release_undone(core_activity, announced, FOLLOW_TYPES)
                            log_incoming_ap(id, APLOG_UNDO_FOLLOW, APLOG_SUCCESS, saved_json)
                            return
                        if isinstance(target, Feed):
                            feed = target
                            member = session.query(FeedMember).filter_by(user_id=user.id, feed_id=feed.id).first()
                            join_request = session.query(FeedJoinRequest).filter_by(user_id=user.id, feed_id=feed.id).first()
                            if member:
                                session.delete(member)
                                feed.subscriptions_count -= 1
                            if join_request:
                                session.delete(join_request)
                            session.commit()
                            cache.delete_memoized(feed_membership, user, feed)
                            if member or join_request:   # R-UNDORELEASE
                                _release_undone(core_activity, announced, FOLLOW_TYPES)
                            log_incoming_ap(id, APLOG_UNDO_FOLLOW, APLOG_SUCCESS, saved_json)
                            return
                        if isinstance(target, Blocklist):
                            blocklist = target
                            member = session.query(BlocklistMember).filter_by(user_id=user.id, blocklist_id=blocklist.id).first()
                            if member and not member.is_owner:
                                session.delete(member)
                                blocklist.subscriptions_count = max((blocklist.subscriptions_count or 1) - 1, 0)
                                session.commit()
                                cache.delete_memoized(blocklist_membership, user, blocklist)
                            log_incoming_ap(id, APLOG_UNDO_FOLLOW, APLOG_SUCCESS, saved_json)
                            return
                        if isinstance(target, User):
                            local_user = target
                            remote_user = user
                            # S1.1: any inbound row, so a pending (None) or rejected (False) request can be withdrawn
                            # too; is_inward keeps their Undo from touching OUR outward follow of them (same pair)
                            follower = session.query(UserFollower).filter_by(local_user_id=local_user.id,
                                                                    remote_user_id=remote_user.id, is_inward=True).first()
                            if follower:
                                session.delete(follower)
                                session.commit()
                                _release_undone(core_activity, announced, FOLLOW_TYPES)   # R-UNDORELEASE
                                log_incoming_ap(id, APLOG_UNDO_FOLLOW, APLOG_SUCCESS, saved_json)
                            return
                        if not target:
                            log_incoming_ap(id, APLOG_UNDO_FOLLOW, APLOG_FAILURE, saved_json, 'Unfound target')
                        return

                    if core_activity['object']['type'] == 'Delete':  # Restore something previously deleted
                        if isinstance(core_activity['object']['object'], str):
                            ap_id = core_activity['object']['object']  # lemmy
                        else:
                            ap_id = core_activity['object']['object']['id']  # kbin

                        restorer = user
                        to_restore = find_liked_object(
                            ap_id)  # a user or a mod/admin is undoing the delete of a post or reply
                        if to_restore:
                            if not to_restore.deleted:
                                log_incoming_ap(id, APLOG_UNDO_DELETE, APLOG_IGNORED, saved_json,
                                                'Activity about local content which is already restored')
                            elif announced and (community is None or to_restore.community_id != community.id):
                                # When Announced, the inner actor is unverified so only the content's own community can vouch for it
                                log_incoming_ap(id, APLOG_UNDO_DELETE, APLOG_FAILURE, saved_json, 'Restore: Announced by a different community')
                            else:
                                reason = core_activity['object']['summary'] if 'summary' in core_activity['object'] else ''
                                if restore_post_or_comment(restorer, to_restore, store_ap_json, request_json, reason) \
                                        and not announced and to_restore.visibility in OPEN_VISIBILITIES:
                                    announce_activity_to_followers(to_restore.community, user, request_json)
                        elif not announced:
                            # no content found. check if it was a PM
                            updated_message = session.query(ChatMessage).filter_by(ap_id=ap_id, sender_id=restorer.id).first()
                            if updated_message:
                                updated_message.deleted = False
                                session.commit()
                                log_incoming_ap(id, APLOG_UNDO_DELETE, APLOG_SUCCESS, saved_json,
                                            f"Delete: PM {ap_id} restored")
                        return

                    if core_activity['object']['type'] in ('Like', 'Dislike', 'EmojiReact'):  # Undoing an upvote, downvote or reaction
                        post = comment = None
                        target_ap_id = core_activity['object']['object']
                        if core_activity['object']['type'] == 'EmojiReact':
                            # An EmojiReact is stored as the user's vote carrying its emoji (process_upvote); its Undo
                            # takes back only such a vote, and only while it carries the emoji named (interop C1 item 3)
                            post_or_comment, undone = undo_reaction(target_ap_id, user,
                                                                    core_activity['object'].get('content'))
                            if post_or_comment and not undone:
                                log_incoming_ap(id, APLOG_UNDO_VOTE, APLOG_IGNORED, saved_json,
                                                'Undo EmojiReact: no reaction to take back')
                                return
                        else:
                            # PeerTube changes a rating by sending the new one before the Undo of the old one, so
                            # there an Undo of a Like takes back only a like, of a Dislike only a dislike. Lemmy names
                            # every vote it undoes a Like, a dislike too: from other servers an Undo takes back the vote.
                            undone_type = core_activity['object']['type']
                            held = held_vote_direction(target_ap_id, user)
                            if held is not None and held != (1 if undone_type == 'Like' else -1) and \
                                    user.instance is not None and user.instance.software == 'peertube':
                                log_incoming_ap(id, APLOG_UNDO_VOTE, APLOG_IGNORED, saved_json,
                                                f'Undo {undone_type}: the vote held is the other way')
                                return
                            undone = held is not None
                            post_or_comment = undo_vote(comment, post, target_ap_id, user)
                        if post_or_comment:
                            if undone:   # R-UNDORELEASE: a re-sent Like may reuse the id
                                _release_undone(core_activity, announced, VOTE_TYPES)
                            log_incoming_ap(id, APLOG_UNDO_VOTE, APLOG_SUCCESS, saved_json)
                            if not announced and post_or_comment.visibility in OPEN_VISIBILITIES:
                                announce_activity_to_followers(post_or_comment.community, user, request_json, can_batch=True)
                        else:
                            log_incoming_ap(id, APLOG_UNDO_VOTE, APLOG_FAILURE, saved_json,
                                            'Unfound object ' + target_ap_id)
                        return

                    if core_activity['object']['type'] == 'Announce':  # Undoing a boost from a microblogging platform
                        # `user` comes from the signed outer actor, resolved by process_inbox_request.
                        # Never read the actor from the inner object.
                        target_ap_id = announce_target_uri(core_activity['object'])
                        post = undo_boost(target_ap_id, user)
                        if post:
                            log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_SUCCESS, saved_json)
                        else:
                            log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_IGNORED, saved_json,
                                            'Unfound object for Undo Announce ' + str(target_ap_id))
                        return

                    if core_activity['object']['type'] == 'Lock':  # Undo of post lock
                        mod = user
                        post = None
                        post_reply = None
                        target_ap_id = core_activity['object']['object']
                        if '/post/' in target_ap_id:
                            post = Post.get_by_ap_id(target_ap_id)
                            if post is None:
                                post_reply = PostReply.get_by_ap_id(target_ap_id)
                        elif '/comment/' in target_ap_id:
                            post_reply = PostReply.get_by_ap_id(target_ap_id)
                        else:
                            post = Post.get_by_ap_id(target_ap_id)
                            if post is None:
                                post_reply = PostReply.get_by_ap_id(target_ap_id)
                        # The reason travels on the inner Lock; the outer Undo's is a fallback (D111)
                        reason = core_activity['object'].get('summary') or core_activity.get('summary', '')
                        if post:
                            # When Announced, the inner actor is unverified so only the post's own community can vouch for it
                            if announced and (community is None or post.community_id != community.id):
                                log_incoming_ap(id, APLOG_LOCK, APLOG_FAILURE, saved_json, 'Unlock: Announced by a different community')
                            elif post.community.is_moderator(mod) or post.community.is_instance_admin(mod):
                                post.comments_enabled = True
                                session.commit()
                                add_to_modlog('unlock_post', actor=mod, target_user=post.author, reason=reason,
                                              community=post.community, post=post,
                                              link_text=shorten_string(post.title), link=f'post/{post.id}')
                                log_incoming_ap(id, APLOG_LOCK, APLOG_SUCCESS, saved_json)
                                relay_moderation(post.community, mod, core_activity, announced)
                            else:
                                log_incoming_ap(id, APLOG_LOCK, APLOG_FAILURE, saved_json, 'Unlock: Does not have permission')
                        elif post_reply:
                            if announced and (community is None or post_reply.community_id != community.id):
                                log_incoming_ap(id, APLOG_LOCK, APLOG_FAILURE, saved_json, 'Unlock: Announced by a different community')
                            elif post_reply.community.is_moderator(mod) or post_reply.community.is_instance_admin(mod):
                                post_reply.replies_enabled = True
                                session.execute(text(
                                    'update post_reply set replies_enabled = :replies_enabled where path @> ARRAY[:parent_id]'),
                                                   {'parent_id': post_reply.id, 'replies_enabled': True})
                                session.commit()
                                add_to_modlog('unlock_post_reply', actor=mod, target_user=post_reply.author, reason=reason,
                                              community=post_reply.community, reply=post_reply,
                                              link_text=shorten_string(post_reply.body), link=f'post/{post_reply.post_id}#comment_{post_reply.id}')
                                log_incoming_ap(id, APLOG_LOCK, APLOG_SUCCESS, saved_json)
                                relay_moderation(post_reply.community, mod, core_activity, announced)
                            else:
                                log_incoming_ap(id, APLOG_LOCK, APLOG_FAILURE, saved_json, 'Unlock: Does not have permission')
                        if not post and not post_reply:
                            log_incoming_ap(id, APLOG_LOCK, APLOG_FAILURE, saved_json, 'Unlock: post not found')
                        return

                    if core_activity['object']['type'] == 'Block':  # Undo of user ban
                        if announced and store_ap_json:
                            core_activity['cc'] = []  # cut very long list of instances
                            core_activity['object']['cc'] = []

                        unblocker = user
                        unblocked_ap_id = _id_of(core_activity['object'].get('object')).lower()   # as Block above
                        if not unblocked_ap_id:
                            log_incoming_ap(id, APLOG_USERBAN, APLOG_FAILURE, saved_json, 'Block object is not an actor ID')
                            return
                        unblocked = session.query(User).filter_by(ap_profile_id=unblocked_ap_id).first()
                        if not unblocked:
                            log_incoming_ap(id, APLOG_USERBAN, APLOG_IGNORED, saved_json, 'Does not exist here')
                            return
                        if 'target' not in core_activity['object']:   # a person's unblock (Mastodon): as Block above
                            block = session.query(UserBlock).filter_by(blocker_id=unblocker.id,
                                                                        blocked_id=unblocked.id).first()
                            if block:
                                session.delete(block)
                                session.commit()
                                log_incoming_ap(id, APLOG_USERBLOCK, APLOG_SUCCESS, saved_json)
                            else:
                                log_incoming_ap(id, APLOG_USERBLOCK, APLOG_IGNORED, saved_json, 'Not blocked')
                            return
                        # in future, we'll need to know who banned a user, so this activity doesn't unban a user that was bannned by a local admin

                        # (no removeData field in an undo/ban - cannot restore without knowing if deletion was part of ban, or different moderator action)
                        target = core_activity['object']['target']
                        if target.count('/') < 4:  # undo of site ban
                            if not unblocker.is_instance_admin():
                                log_incoming_ap(id, APLOG_USERBAN, APLOG_FAILURE, saved_json, 'Does not have permission')
                                return
                            if unblocked.is_local():
                                unban_user(user, unblocked, None, core_activity)
                                log_incoming_ap(id, APLOG_USERBAN, APLOG_MONITOR, request_json,
                                                'Remote Admin in unbanning one of our users from their site')
                                return
                            if unblocked.instance_id != unblocker.instance_id:
                                # Only reverse the ban if it was auto-applied because of this instance (see /admin/user/auto_ban) -
                                # also don't let a remote instance unban someone our own admins banned
                                auto_ban_marker = session.query(InstanceBan).filter_by(user_id=unblocked.id,
                                                                                       instance_id=unblocker.instance_id,
                                                                                       auto_ban=True).first()
                                if auto_ban_marker:
                                    session.delete(auto_ban_marker)
                                    unblocked.banned = False
                                    unblocked.banned_until = None
                                    session.commit()
                                    reason = shorten_string(core_activity['object']['summary'], 255) \
                                        if 'summary' in core_activity['object'] else ''
                                    add_to_modlog('unban_user', actor=unblocker, target_user=unblocked, reason=reason,
                                                  link_text=unblocked.display_name(), link=f'u/{unblocked.link()}')
                                    log_incoming_ap(id, APLOG_USERBAN, APLOG_SUCCESS, saved_json,
                                                    'Auto-ban reversed by the instance that issued the ban')
                                else:
                                    log_incoming_ap(id, APLOG_USERBAN, APLOG_MONITOR, request_json,
                                                    'Remote Admin is unbanning a user of a different instance from their site')
                                return

                            unblocked.banned = False
                            unblocked.banned_until = None
                            session.commit()
                            log_incoming_ap(id, APLOG_USERBAN, APLOG_SUCCESS, saved_json)
                        else:  # undo community ban (community will already known if activity was Announced)
                            community = community if community else find_actor_or_create_cached(target, community_only=True)
                            if not community:
                                log_incoming_ap(id, APLOG_USERBAN, APLOG_IGNORED, saved_json,
                                                'Blocked or unfound community')
                                return
                            if not community.is_moderator(unblocker) and not community.is_instance_admin(unblocker):
                                log_incoming_ap(id, APLOG_USERBAN, APLOG_FAILURE, saved_json, 'Does not have permission')
                                return

                            unban_user(unblocker, unblocked, community, core_activity)
                            log_incoming_ap(id, APLOG_USERBAN, APLOG_SUCCESS, saved_json)
                            relay_moderation(community, unblocker, core_activity, announced)
                        return

                    if core_activity['object']['type'] == 'ChooseAnswer':
                        target_ap_id = core_activity['object']['object']
                        post_reply = PostReply.get_by_ap_id(target_ap_id)
                        if post_reply:
                            with app_pkg.redis_client.lock(f"lock:post_reply:{post_reply.id}", timeout=10, blocking_timeout=6):
                                post_reply.answer = False
                                session.commit()
                            log_incoming_ap(id, APLOG_LOCK, APLOG_SUCCESS, saved_json)
                        return

                    # Interop C1 item 3: an Undo of an Add runs the Remove, an Undo of a Remove runs the Add, with the
                    # original handlers' authority checks. `user` is the signed Undo's actor, never the inner one's.
                    if core_activity['object']['type'] == 'Add':
                        process_remove(core_activity['object'], user, community, feed, announced, id, saved_json,
                                       session, undo=True, relay=core_activity)
                        return

                    if core_activity['object']['type'] == 'Remove':
                        process_add(core_activity['object'], user, community, feed, announced, id, saved_json,
                                    session, undo=True, relay=core_activity)
                        return

                    if core_activity['object']['type'] == 'Flag':  # Withdraw a report (interop C1 item 3)
                        result, message = withdraw_flag(user, core_activity['object'], session)
                        log_incoming_ap(id, APLOG_REPORT, result, saved_json, message)
                        return

                    log_incoming_ap(id, APLOG_MONITOR, APLOG_PROCESSING, request_json, 'Unmatched activity')

                if core_activity['type'] == 'QuoteRequest':
                    post_ap = core_activity['object']
                    if isinstance(core_activity.get('instrument'), str):  # the instrument may be just the post's URI
                        their_post_ap = core_activity['instrument']
                    elif not isinstance(core_activity.get('instrument'), dict) or 'id' not in core_activity['instrument']:
                        log_incoming_ap(id, APLOG_QUOTEBOOST, APLOG_FAILURE, saved_json, 'QuoteRequest has no instrument id')
                        return
                    else:
                        their_post_ap = core_activity['instrument']['id']
                    process_quote_boost(core_activity, post_ap, their_post_ap)
                    log_incoming_ap(id, APLOG_QUOTEBOOST, APLOG_SUCCESS, saved_json)
        except Exception:
            session.rollback()
            raise
        finally:
            current_relay_id.reset(token)   # before close(): a raising close must not leak relay_id into the next task
            current_ld_signed.reset(ld_token)
            current_as_sent.reset(as_sent_token)
            current_signed_at.reset(signed_at_token)
            session.close()


def process_announced_objects(request_json, objects, id, saved_json, store_ap_json, ld_signed=False):
    """Process each object of an Announce of a list or OrderedCollection as its own single-object Announce.

    D54 (owner ruling): a nested list or collection is refused rather than recursed into, and at most
    ANNOUNCE_MAX_OBJECTS objects are processed, the excess logged. `ld_signed` goes with each, so every object of
    an LD-accepted Announce gets the R-LDANNOUNCE refetch."""
    # an item's type may be an array (interop C1 item 8): a collection among its entries makes it one
    if any(isinstance(obj, list) or (isinstance(obj, dict) and any(
            kind in ('Collection', 'OrderedCollection')
            for kind in (obj['type'] if isinstance(obj.get('type'), list) else [obj.get('type')])))
           for obj in objects):
        log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_FAILURE, saved_json, 'Announced list contains a nested list or collection')
        return
    if len(objects) > ANNOUNCE_MAX_OBJECTS:
        log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_IGNORED, saved_json,
                        f'Announced list has {len(objects)} objects; only the first {ANNOUNCE_MAX_OBJECTS} were processed')
    for obj in objects[:ANNOUNCE_MAX_OBJECTS]:
        # Convert each object into an identical Announce activity containing just that object
        fake_activity = request_json.copy()
        fake_activity['object'] = obj
        # Process the Announce (with single object) as normal; ld_signed only when set (rolling deploy)
        process_inbox_request(fake_activity, store_ap_json, **({'ld_signed': True} if ld_signed else {}))


@celery.task
def apply_delayed_delete(announce_json, store_ap_json, community_id):
    """Apply a moderator's Announced cross-origin Delete once cross_origin_delete_delay has passed (spec Amendment A).

    If the object is already gone here -- the home server's own Delete arrived first, or it was never stored -- there
    is nothing left to do. An object that is now in a community other than the announcing one (`community_id`) is
    beyond that community's moderators (ruling R-SAMECOMMUNITY): the Delete is dropped. Otherwise the Announce goes
    back through the dispatcher, skipping the S4 check that deferred it, so the Delete is recorded as the
    moderator's removal."""
    with current_app.app_context():
        saved_json = announce_json if store_ap_json else None
        object_id = _id_of(announce_json['object'].get('object'))
        session = get_task_session()
        try:
            live = (session.query(Post.community_id).filter_by(ap_id=object_id, deleted=False).first() or
                    session.query(PostReply.community_id).filter_by(ap_id=object_id, deleted=False).first())
        finally:
            session.close()
        if live is None:
            log_incoming_ap(announce_json['id'], APLOG_DELETE, APLOG_IGNORED, saved_json,
                            "Delete superseded by the home server's")
            return
        if live.community_id != community_id:
            log_incoming_ap(announce_json['id'], APLOG_DELETE, APLOG_FAILURE, saved_json,
                            'Announced Delete by a moderator: the object is not in the announcing community')
            return
        process_inbox_request(announce_json, store_ap_json, announce_verified=True)


@celery.task
def process_delete_request(request_json, store_ap_json, ld_signed=False):
    with current_app.app_context():
        session = get_task_session()
        ld_token = current_ld_signed.set(ld_signed)   # log_incoming_ap marks this delivery's rows unreplayable
        try:
            with patch_db_session(session):
                # this function processes self-deletes (retain case here, as user_removed_from_remote_server() uses a JSON request)
                # interop C1 item 8: the log keeps the document as sent; everything below reads the normalised copy
                raw_json = request_json
                saved_json = raw_json if store_ap_json else None
                id = raw_json['id']
                request_json = normalise_activity_types(raw_json)
                if request_json is None:
                    log_incoming_ap(id, APLOG_DELETE, APLOG_FAILURE, saved_json, NO_STRING_TYPE_MESSAGE)
                    return
                if ld_signed:   # R-LDDOWNGRADE: an LD-signed self-delete needs the origin to have stopped serving the actor
                    verified, reason = verify_ld_accepted_activity(request_json)
                    if verified is None:
                        log_incoming_ap(id, APLOG_DELETE, APLOG_FAILURE, saved_json, f'LD-signed activity dropped: {reason}')
                        return
                user_ap_id = request_json['actor']
                user = session.query(User).filter_by(ap_profile_id=user_ap_id.lower()).first()
                if user:
                    if ('removeData' in request_json and request_json['removeData'] is True) or user.created_very_recently():
                        user.purge_content()
                    user.deleted = True
                    user.deleted_by = user.id
                    user.delete_dependencies()
                    session.commit()
                    with patch_db_session(session):
                        log_incoming_ap(id, APLOG_DELETE, APLOG_SUCCESS, saved_json)
        except Exception:
            session.rollback()
            raise
        finally:
            current_ld_signed.reset(ld_token)
            session.close()


# Announces incoming activity back out to subscribers
# if is_flag is set, the report is just sent to any remote mods and the reported user's instance
def relay_moderation(community: Community, mod: User, activity: dict, announced: bool):
    """A moderator's action in a community, taken here: when it came straight from the moderator's server (a
    moderator on another server), and the community is ours, the community announces it to its followers, as it
    announces a local moderator's (shared/tasks: locks, adds, bans). An Announced one is the community's own already,
    and one a relay forwarded is not broadcast again, as relayed content never is (the Create and Update paths)."""
    if not announced and current_relay_id.get() is None:
        announce_activity_to_followers(community, mod, activity)


def announce_activity_to_followers(community: Community, creator: User, activity, can_batch=False,
                                   is_flag=False, admin_instance_id=None):

    # avoid announcing activity sent to local users unless it is also in a local community
    if not community.is_local():
        return

    if creator.banned:
        return

    # a copy, so the caller's dict is untouched (D138), without a peer's bto and bcc: AS2 §7 removes them before
    # delivery, or every follower instance reads them. The inner object keeps a context of its own only when it differs
    # from the envelope's (audit F6): an embedded context is legal JSON-LD (1.1 §4.1) and may define a peer's extension
    # terms the envelope's does not; one the envelope repeats is dropped, as before. Plain-JSON peers ignore the key.
    envelope_context = default_context()
    activity = {key: value for key, value in without_blind_addressing(activity).items()
                if key != '@context' or value != envelope_context}

    announce_activity = {
        '@context': envelope_context,
        "actor": community.public_url(),
        "to": [
            "https://www.w3.org/ns/activitystreams#Public"
        ],
        "object": activity,
        "cc": [
            f"{community.public_url()}/followers"
        ],
        "type": "Announce",
        "id": activity_id('announce', community)
    }
    # checked once, before any of the three ways out below: the batch, the notification server and the send queue
    if refused_outbound(announce_activity, community.public_url()):
        return

    if is_flag:
        instances = community.following_instances(include_dormant=True, mod_hosts_only=True)
        # the reported author's instance hears of the report too, unless it is one of ours
        if admin_instance_id is not None and admin_instance_id not in hosted_instance_ids() and \
                not any(i.id == admin_instance_id for i in instances):
            admin_instance = db.session.get(Instance, admin_instance_id)
            if admin_instance:
                instances.append(admin_instance)
    else:
        instances = community.following_instances(include_dormant=True)

    send_async = []
    batched = []
    for instance in instances:
        # awaken dormant instances if they've been sleeping for long enough to be worth trying again
        awaken_dormant_instance(instance)

        # All good? Send!
        if instance and instance.online() and instance.inbox and not instance_banned(instance.inbox):
            if creator.instance_id != instance.id:  # don't send it to the instance that hosts the creator as presumably they already have the content
                if can_batch and (instance.software == 'piefed' or instance.software == 'pylova'):
                    batched.append(ActivityBatch(instance_id=instance.id, community_id=community.id,
                                                 payload=activity))
                else:
                    if current_app.config['NOTIF_SERVER'] and is_vote(announce_activity):   # Votes make up a very high percentage of activities, so it is more efficient to send them via piefed_notifs. However piefed_notifs does not retry failed sends. For votes this is acceptable.
                        send_async.append(HttpSignature.signed_request(instance.inbox, announce_activity,
                                                                       community.private_key,
                                                                       community.ap_profile_id + '#main-key',
                                                                       send_via_async=True))
                    else:
                        send_to_remote_instance_fast(instance.inbox, community.private_key, community.ap_profile_id, announce_activity)

    if batched:   # one commit for every batched instance, not one each
        db.session.add_all(batched)
        db.session.commit()

    # send announce_activity via redis pub/sub to piefed_notifs service, none for one of our domains (plan C4)
    publish_async_posts(send_async)


@bp.route('/c/<actor>/outbox', methods=['GET'])
def community_outbox(actor):
    actor = actor.strip()
    # D177, as user_outbox above
    if not is_activitypub_request():
        return redirect(url_for('activitypub.community_profile', actor=actor))
    community: Community = Community.query.filter(local_clause(Community, actor), Community.banned.is_(False)).first()
    if community is not None:
        if community_local_only(community) or owned_elsewhere(community):
            abort(404)   # as community_profile: a local-only community does not exist to other servers
        if community.local_only or community.private:
            abort(403)
        listed = Post.query.filter(Post.community_id == community.id, Post.deleted == False,
                                   Post.status > POST_STATUS_REVIEWING, Post.local_only.isnot(True),
                                   listable_clause(Post))
        # sticky posts first, newest first within each, as the one page this served before paging
        ordered = listed.order_by(desc(Post.sticky).nulls_last(), desc(Post.posted_at), desc(Post.id))

        community_data = paged_outbox(
            community_collection_id(community, 'outbox'), listed.count(),
            lambda offset, limit: [post_to_activity(post, community)
                                   for post in ordered.offset(offset).limit(limit).all()])

        resp = jsonify(community_data)
        resp.content_type = ap_media_type()
        resp.headers.set('Cache-Control', AP_CACHE_COLLECTION)
        resp.headers.set('Vary', 'Accept')
        return resp
    else:
        abort(404)


@bp.route('/c/<actor>/featured', methods=['GET'])
def community_featured(actor):
    actor = actor.strip()
    # D177, as user_outbox above
    if not is_activitypub_request():
        return redirect(url_for('activitypub.community_profile', actor=actor))
    community = Community.query.filter(local_clause(Community, actor), Community.banned.is_(False)).first()
    if community is not None:
        if community_local_only(community) or owned_elsewhere(community):
            abort(404)   # as community_profile
        if community.local_only or community.private:
            abort(403)
        posts = Post.query.filter_by(community_id=community.id, sticky=True, deleted=False).filter(
            Post.status >= POST_STATUS_PUBLISHED, Post.local_only.isnot(True), listable_clause(Post)).all()

        community_data = {
            "@context": default_context(),
            "type": "OrderedCollection",
            "id": community_collection_id(community, 'featured'),
            "totalItems": len(posts),
            "orderedItems": []
        }

        for post in posts:
            community_data['orderedItems'].append(post_to_page(post))

        resp = jsonify(community_data)
        resp.content_type = ap_media_type()
        resp.headers.set('Cache-Control', AP_CACHE_COLLECTION)
        resp.headers.set('Vary', 'Accept')
        return resp
    else:
        abort(404)


@bp.route('/c/<actor>/moderators', methods=['GET'])
def community_moderators_route(actor):
    actor = actor.strip()
    # D177, as user_outbox above
    if not is_activitypub_request():
        return redirect(url_for('activitypub.community_profile', actor=actor))
    community = Community.query.filter(local_clause(Community, actor), Community.banned.is_(False)).first()
    if community is not None:
        if community_local_only(community) or owned_elsewhere(community):
            abort(404)   # as community_profile
        if community.local_only or community.private:
            abort(403)   # S3.4: as the community actor document; these never federate
        moderator_ids = community_moderators(community.id)
        # a local-only moderator (one made before add_mod_to_community refused it) does not exist to other servers
        moderators = db.session.query(User).filter(User.id.in_([mod.user_id for mod in moderator_ids]),
                                                   federating_clause(User)).all()
        community_data = {
            "@context": default_context(),
            "type": "OrderedCollection",
            "id": community_collection_id(community, 'moderators'),
            "totalItems": len(moderators),
            "orderedItems": []
        }

        for moderator in moderators:
            community_data['orderedItems'].append(moderator.public_url())

        resp = jsonify(community_data)
        resp.content_type = ap_media_type()
        resp.headers.set('Cache-Control', AP_CACHE_COLLECTION)
        resp.headers.set('Vary', 'Accept')
        return resp
    else:
        abort(404)


@bp.route('/c/<actor>/followers', methods=['GET'])
def community_followers(actor):
    actor = actor.strip()
    # D177, as user_outbox above
    if not is_activitypub_request():
        return redirect(url_for('activitypub.community_profile', actor=actor))
    community = Community.query.filter(local_clause(Community, actor), Community.banned.is_(False)).first()
    if community is not None:
        if community_local_only(community) or owned_elsewhere(community):
            abort(404)   # as community_profile
        if community.local_only or community.private:
            abort(403)   # S3.4: as the community actor document; these never federate
        result = {
            "@context": default_context(),
            "id": community_collection_id(community, 'followers'),
            "type": "Collection",
            "totalItems": community_members(community.id),
            "items": []  # D175: intended (owner ruling) - a real count, but the member list is private
        }
        resp = jsonify(result)
        resp.content_type = ap_media_type()
        resp.headers.set('Cache-Control', AP_CACHE_COLLECTION)
        resp.headers.set('Vary', 'Accept')
        return resp
    else:
        abort(404)


@bp.route('/c/<actor>/following', methods=['GET'])
def community_following(actor):
    """Interop C5: a community follows nothing, so its following collection is always empty, count-only as the
    rest. Looked up and refused exactly as community_followers."""
    actor = actor.strip()
    if not is_activitypub_request():
        return redirect(url_for('activitypub.community_profile', actor=actor))
    community = Community.query.filter(local_clause(Community, actor), Community.banned.is_(False)).first() or abort(404)
    if community_local_only(community) or owned_elsewhere(community):
        abort(404)
    if community.local_only or community.private:
        abort(403)
    return count_only_collection(community_collection_id(community, 'following'), 0)


@bp.route('/u/<actor>/followers', methods=['GET'])
def user_followers(actor):
    actor = actor.strip()
    # D177, as user_outbox above
    if not is_activitypub_request():
        return redirect(url_for('activitypub.user_profile', actor=actor))
    user = local_actor_user(actor)
    # another server is no viewer the settings exempt
    hidden = profile_privacy.followers_shown(user, None) == profile_privacy.FOLLOWERS_NONE
    return count_only_collection(user.followers_url(), None if hidden else user_followers_count(user.id))


@bp.route('/u/<actor>/following', methods=['GET'])
def user_following(actor):
    actor = actor.strip()
    # D177, as user_outbox above
    if not is_activitypub_request():
        return redirect(url_for('activitypub.user_profile', actor=actor))
    user = local_actor_user(actor)
    following = f"{user.public_url()}/following"
    if bearer_credentials(request.headers.get('Authorization')) is None:   # anyone: the count (interop C1 item 6)
        return count_only_collection(following, user_following_count(user.id))
    if (refused := c2s.following_reader_refused(user)) is not None:   # C2S stage 4, spec 2026-12-19 F5
        return refused
    if 'page' not in request.args:   # F1
        document = {"@context": default_context(), "type": "OrderedCollection", "id": following,
                    "first": f"{following}?page=true"}
    else:   # F2-F4
        rows, cursor, more = c2s.following_page(user, OUTBOX_PAGE_SIZE)
        this_page = f"{following}?page=true" + (f"&max_id={cursor}" if cursor is not None else '')
        document = {"@context": default_context(), "type": "OrderedCollectionPage", "id": this_page,
                    "partOf": following, "orderedItems": [actor_id for _, _, actor_id in rows]}
        if more:
            document['next'] = f"{following}?page=true&max_id={c2s.following_cursor(*rows[-1][:2])}"
    resp = jsonify(document)
    resp.content_type = ap_media_type()
    resp.headers.set('Cache-Control', 'private, no-store')
    resp.headers.set('Vary', 'Accept, Authorization')
    return resp


@bp.route('/u/<actor>/liked', methods=['GET'])
def user_liked(actor):
    actor = actor.strip()
    # D177, as user_outbox above
    if not is_activitypub_request():
        return redirect(url_for('activitypub.user_profile', actor=actor))
    user = local_actor_user(actor)
    if bearer_credentials(request.headers.get('Authorization')) is None:   # anyone: the count (interop C5)
        return count_only_collection(f"{user.public_url()}/liked", user_liked_count(user))
    if (refused := c2s.liked_reader_refused(user)) is not None:   # C2S stage 3, spec 2026-12-19-c2s-liked-read L5
        return refused
    liked = f"{user.public_url()}/liked"
    if 'page' not in request.args:   # L1
        document = {"@context": default_context(), "type": "OrderedCollection", "id": liked,
                    "first": f"{liked}?page=true"}
    else:   # L2-L4
        rows, cursor, more = c2s.liked_page(user, OUTBOX_PAGE_SIZE)
        this_page = f"{liked}?page=true" + (f"&max_id={cursor}" if cursor is not None else '')
        document = {"@context": default_context(), "type": "OrderedCollectionPage", "id": this_page,
                    "partOf": liked,
                    "orderedItems": [{"type": "Like", "actor": user.public_url(), "object": object_id,
                                      "published": ap_datetime(when)} for when, _, _, object_id in rows]}
        if more:
            document['next'] = f"{liked}?page=true&max_id={c2s.liked_cursor(*rows[-1][:3])}"
    resp = jsonify(document)
    resp.content_type = ap_media_type()
    resp.headers.set('Cache-Control', 'private, no-store')
    resp.headers.set('Vary', 'Accept, Authorization')
    return resp


@bp.route('/u/<actor>/bookmarks', methods=['GET'])
def user_bookmarks(actor):
    """The owner reads their saves (C2S stage 22, spec 2026-12-24-c2s-votes-boosts-saves-design S2): the saved posts
    and comments as the timelines list them, newest saved first, keyset-paged as the liked read."""
    actor = actor.strip()
    if not is_activitypub_request():   # D177, as the outbox
        return redirect(url_for('activitypub.user_profile', actor=actor))
    user = local_actor_user(actor)
    if (refused := c2s.saves_reader_refused(user)) is not None:   # as L5
        return refused
    address = bookmarks_url(user)
    context = default_context() + [c2s_terms(user)]
    if 'page' not in request.args:
        return _owner_collection({"@context": context, "type": "OrderedCollection", "id": address,
                                  "first": f"{address}?page=true"})
    shown, cursor, following = c2s.saved_page(user, OUTBOX_PAGE_SIZE)
    document = {"@context": context, "type": "OrderedCollectionPage",
                "id": f"{address}?page=true" + (f"&max_id={cursor}" if cursor is not None else ''),
                "partOf": address, "orderedItems": [readers_create(saved, user) for saved in shown]}
    if following is not None:
        document['next'] = f"{address}?page=true&max_id={following}"
    return _owner_collection(document)


@bp.route('/u/<actor>/search', methods=['GET'])
def user_search(actor):
    """The owner searches posts or people among what this server holds (C2S stage 23, spec
    2026-12-24-c2s-sort-search-design R3), as the website's search finds them, in numbered pages."""
    actor = actor.strip()
    if not is_activitypub_request():   # D177: a browser goes to the website's search
        return redirect(url_for('search.run_search'))
    user = local_actor_user(actor)
    if (refused := c2s.search_reader_refused(user)) is not None:
        return refused
    kind = request.args.get('type', '')
    if kind not in c2s.SEARCH_TYPES:
        return c2s.unknown('type')
    address = f"{search_url(user)}?{urlencode({'type': kind, 'q': c2s.search_text()})}"
    context = default_context() + [c2s_terms(user)]
    if 'page' not in request.args:
        return _owner_collection({"@context": context, "type": "OrderedCollection", "id": address,
                                  "first": f"{address}&page=1"})
    rows, number, more = c2s.search_page(user, kind, OUTBOX_PAGE_SIZE)
    items = _listed(user, 'home', rows) if kind == 'posts' else [c2s.person_item(user, row) for row in rows]
    document = {"@context": context, "type": "OrderedCollectionPage", "id": f"{address}&page={number}",
                "partOf": address, "orderedItems": items}
    if more:
        document['next'] = f"{address}&page={number + 1}"
    return _owner_collection(document)


@bp.route('/u/<actor>/tag', methods=['GET'])
def user_tag(actor):
    """The posts with a hashtag, as the website's tag page shows them to the owner (C2S stage 26, spec
    2026-12-25-c2s-links-design L5), newest first in numbered pages."""
    actor = actor.strip()
    if not is_activitypub_request():   # D177: a browser goes to the website's tag page
        return redirect(url_for('tag.show_tag', tag=c2s.tag_name())) if c2s.tag_name() else abort(404)
    user = local_actor_user(actor)
    if (refused := c2s.tag_reader_refused(user)) is not None:
        return refused
    address = f"{tag_posts_url(user)}?{urlencode({'name': c2s.tag_name()})}"
    context = default_context() + [c2s_terms(user)]
    if 'page' not in request.args:
        return _owner_collection({"@context": context, "type": "OrderedCollection", "id": address,
                                  "first": f"{address}&page=1"})
    rows, number, more = c2s.tag_page(user, OUTBOX_PAGE_SIZE)
    document = {"@context": context, "type": "OrderedCollectionPage", "id": f"{address}&page={number}",
                "partOf": address, "orderedItems": _listed(user, 'posts', rows)}
    if more:
        document['next'] = f"{address}&page={number + 1}"
    return _owner_collection(document)


@bp.route('/u/<actor>/proxy', methods=['POST'])
@require_oauth()
def post_user_proxy(actor):
    """The owner opens what an address names, held here or fetched from its own server (C2S stage 26, spec
    2026-12-25-c2s-links-design L2-L4): this server's view of it, as the owner's reads show it."""
    user = local_actor_user(actor.strip())
    if (refused := c2s_proxy.proxy_refused(user)) is not None:
        return refused
    if (refused := c2s_proxy.limited(user)) is not None:
        return refused
    url = c2s_proxy.requested_address()
    if url is None:
        return jsonify({'error': 'Send one https id'}), 400
    found = c2s_proxy.resolved(user, url)
    context = default_context() + [c2s_terms(user)]
    if isinstance(found, Post):
        return _owner_collection({"@context": context, **readers_create(found, user)})
    if isinstance(found, PostReply):
        activity = readers_create(found.post, user)
        activity['object']['highlight'] = readers_create(found, user)['object']['id']
        return _owner_collection({"@context": context, **activity})
    if isinstance(found, User):
        return _owner_collection({"@context": context, **c2s.person_item(user, found)})
    if isinstance(found, Community):
        return _owner_collection({"@context": context, **community_item(user, found, c2s.is_joined(user, found))})
    return jsonify({'error': 'not found'}), 404


@bp.route('/u/<actor>/notifications', methods=['GET'])
def user_notifications(actor):
    """The owner reads their notifications (C2S stage 5, spec 2026-12-19-c2s-notifications-read-design): replies,
    mentions and new followers, as ordinary activities, newest first by a `max_id` cursor. Owner only; read-only."""
    actor = actor.strip()
    if not is_activitypub_request():   # D177, as the outbox
        return redirect(url_for('activitypub.user_profile', actor=actor))
    user = local_actor_user(actor)
    if (refused := c2s.notifications_reader_refused(user)) is not None:   # N5
        return refused
    notifications = notifications_url(user)
    context = default_context() + [c2s_terms(user)]
    if 'page' not in request.args:   # N1
        document = {"@context": default_context() + [{**c2s_terms(user), **UNREAD_ITEMS_TERM}],
                    "type": "OrderedCollection", "id": notifications,
                    "first": f"{notifications}?page=true",
                    "unreadItems": c2s.unread_notifications_count(user)}   # spec 2026-12-21-c2s-media-design M6
    else:   # N2-N4
        told, cursor, last, more = c2s.notifications_page(user, OUTBOX_PAGE_SIZE)
        this_page = f"{notifications}?page=true" + (f"&max_id={cursor}" if cursor is not None else '')
        items, seen = [], set()
        for notification, author, subject in told:
            item = notification_item(user, notification, author, subject)
            if item['id'] not in seen:   # a comment that both replies and mentions is one item (N4)
                seen.add(item['id'])
                items.append(item)
        document = {"@context": context, "type": "OrderedCollectionPage", "id": this_page,
                    "partOf": notifications, "orderedItems": items}
        if more:
            document['next'] = f"{notifications}?page=true&max_id={last}"
    resp = jsonify(document)
    resp.content_type = ap_media_type()
    resp.headers.set('Cache-Control', 'private, no-store')
    resp.headers.set('Vary', 'Accept, Authorization')
    return resp


def notification_item(user, notification, author, subject) -> dict:
    """One notification as an activity (N4): a new follower or follow request as their Follow of the owner, with the
    notification's time and the follower embedded as a post's author is; a reply, a mention or a watched person's, community's or topic's new post as the Create of
    the comment or post, as the owner's other reads render it; any other kind (a message, a ban, a report, ...) as an
    Object with the website's text and link (spec 2026-12-24-c2s-notification-kinds-design W2). Each names its kind
    (W1). `unread` marks one the owner has not read; `notification` is the row's address, which a Read names (spec
    2026-12-20-c2s-notifications-read-state-design R1)."""
    if notification.notif_type in c2s.FOLLOW_KINDS:
        item = {"id": notification_url(user, notification.id), "type": "Follow",
                "actor": reader_media.person_inline(author, reader_media.reader_base(user)),
                "object": user.public_url(), "published": ap_datetime(notification.created_at)}
    elif isinstance(subject, (Post, PostReply)):
        item = readers_create(subject, user)
    else:   # a message, or a kind with no activity of its own (spec 2026-12-24-c2s-notification-kinds-design W2)
        item = {"id": notification_url(user, notification.id), "type": "Object", "name": notification.title or '',
                "published": ap_datetime(notification.created_at)}
        if notification.url:
            item['url'] = urljoin(f'{domain_base_url(owner_domain(user))}/', notification.url)
    item['notificationKind'] = NOTIFICATION_KIND_NAMES[notification.notif_type]   # W1
    item['notification'] = notification_url(user, notification.id)
    if not notification.read:
        item['unread'] = True
    return item


def _owner_collection(document: dict):
    """An owner read's answer: ActivityStreams, never cached by anyone else (K6, as N1)."""
    resp = jsonify(document)
    resp.content_type = ap_media_type()
    resp.headers.set('Cache-Control', 'private, no-store')
    resp.headers.set('Vary', 'Accept, Authorization')
    return resp


def community_item(user, community, joined: bool) -> dict:
    """A community as an owner read lists it (spec 2026-12-20-c2s-communities-read-design K2): a Group with its id as
    this server names it everywhere, name, title, description and icon, its page, the address of its posts as the
    owner is shown them, and whether the owner belongs to it."""
    item = {"type": "Group", "id": community.public_url(), "preferredUsername": community.name,
            "name": community.title or community.name, "url": community.local_url(),
            "posts": community_posts_url(user, community), "joined": joined}
    if community.description_html:
        item['summary'] = community.description_html
    if (icon := reader_media.reader_image(community.icon if community.icon_id is not None else None,
                                          reader_media.reader_base(user))) is not None:   # media M4
        item['icon'] = icon
    return item


def _community_collection(user, address: str, rows, cursor, more: bool, joined, query: str = ''):
    """K3 and K4's collection, or its page: `joined` says for each community whether the owner belongs to it."""
    context = default_context() + [c2s_terms(user)]
    extra = f"&q={quote(query)}" if query else ''
    if 'page' not in request.args:
        return {"@context": context, "type": "OrderedCollection", "id": address + (f"?q={quote(query)}" if query else ''),
                "first": f"{address}?page=true{extra}"}
    document = {"@context": context, "type": "OrderedCollectionPage",
                "id": f"{address}?page=true{extra}" + (f"&max_id={cursor}" if cursor is not None else ''),
                "partOf": address, "orderedItems": [community_item(user, row, joined(row)) for row in rows]}
    if more:
        document['next'] = f"{address}?page=true{extra}&max_id={rows[-1].id}"
    return document


@bp.route('/u/<actor>/communities', methods=['GET'])
def user_communities(actor):
    """The communities the owner joined (C2S stage 6, spec 2026-12-20-c2s-communities-read-design K3), by title."""
    actor = actor.strip()
    if not is_activitypub_request():   # D177, as the outbox
        return redirect(url_for('activitypub.user_profile', actor=actor))
    user = local_actor_user(actor)
    if (refused := c2s.communities_reader_refused(user, 'read:follows')) is not None:   # K6
        return refused
    rows, cursor, more = c2s.joined_communities_page(user, OUTBOX_PAGE_SIZE) if 'page' in request.args \
        else ([], None, False)
    return _owner_collection(_community_collection(user, communities_url(user), rows, cursor, more,
                                                   lambda row: True))


@bp.route('/u/<actor>/communities/all', methods=['GET'])
def user_community_directory(actor):
    """The communities this server knows that the owner may see (K4), most members first; `q` searches them."""
    actor = actor.strip()
    if not is_activitypub_request():
        return redirect(url_for('activitypub.user_profile', actor=actor))
    user = local_actor_user(actor)
    if (refused := c2s.communities_reader_refused(user, 'read:follows')) is not None:
        return refused
    rows, cursor, more = c2s.directory_page(user, OUTBOX_PAGE_SIZE) if 'page' in request.args else ([], None, False)
    return _owner_collection(_community_collection(user, directory_url(user), rows, cursor, more,
                                                   lambda row: c2s.is_joined(user, row), c2s.directory_search()))


@bp.route('/u/<actor>/communities/<int:community_id>', methods=['GET'])
def user_community_posts(actor, community_id):
    """A community's posts as the owner is shown them (K5), newest first, joined or not; 404 for one they may not
    see."""
    actor = actor.strip()
    if not is_activitypub_request():
        return redirect(url_for('activitypub.user_profile', actor=actor))
    user = local_actor_user(actor)
    if (refused := c2s.communities_reader_refused(user, 'read:statuses')) is not None:
        return refused
    community = c2s.seen_community(user, community_id)
    if community is None:
        abort(404)
    address = community_posts_url(user, community)
    context = default_context() + [c2s_terms(user)]
    sort = request.args.get('sort')
    if sort is not None:   # R1: in that order, in numbered pages
        if sort not in c2s.POST_SORTS:
            return c2s.unknown('sort')
        return _sorted_posts(context, address, sort, community)
    if 'page' not in request.args:
        return _owner_collection({"@context": context, "type": "OrderedCollection", "id": address,
                                  "first": f"{address}?page=true", "sorts": list(c2s.POST_SORTS)})
    rows, cursor, more = c2s.community_posts_page(user, community, OUTBOX_PAGE_SIZE)
    document = {"@context": context, "type": "OrderedCollectionPage",
                "id": f"{address}?page=true" + (f"&max_id={cursor}" if cursor is not None else ''),
                "partOf": address, "orderedItems": _listed(user, 'posts', rows)}
    if more:
        document['next'] = f"{address}?page=true&max_id={status_id(rows[-1])}"
    return _owner_collection(document)


def _shown_communities(user, query) -> list:
    """The communities of `query` the owner may see (K4's gates), for a feed's or a topic's `communities` (G2, G5)."""
    return c2s.visible_communities(user).filter(Community.id.in_(query)).all()


def feed_item(user, feed) -> dict:
    """A feed as an owner read lists it (spec 2026-12-26-c2s-feeds-topics-design G2)."""
    ids = c2s_feeds.feed_community_ids(feed)
    shown = {community.id: community for community in _shown_communities(user, ids)}
    item = {"type": "Feed", "id": feed.public_url(), "preferredUsername": feed.name,
            "name": feed.title or feed.name, "url": feed.local_url(), "sensitive": bool(feed.nsfw),
            "nsfl": bool(feed.nsfl), "public": bool(feed.public), "posts": feed_posts_url(user, feed),
            "subscribed": c2s_feeds.is_subscribed(user, feed), "owned": shared_feed.may_edit_feed(feed, user.id),
            "communities": [community_item(user, shown[i], c2s.is_joined(user, shown[i])) for i in ids if i in shown]}
    if feed.description_html:
        item['summary'] = feed.description_html
    if feed.description:   # the Markdown an editor starts from, as a post's source (G2)
        item['source'] = {'content': feed.description, 'mediaType': 'text/markdown'}
    if (icon := reader_media.reader_image(feed.icon if feed.icon_id is not None else None,
                                          reader_media.reader_base(user))) is not None:
        item['icon'] = icon
    return item


def _topic_item(user, node: dict) -> dict:
    """A topic of the tree (G5): its posts' address, name, machine name, communities and sub-topics."""
    topic = node['topic']
    communities = sorted(_shown_communities(user, db.session.query(Community.id).filter(Community.topic_id == topic.id)),
                         key=lambda community: ((community.title or community.name).lower(), community.id))
    return {"type": "OrderedCollection", "id": topic_posts_url(user, topic), "name": topic.name,
            "preferredUsername": topic.machine_name,
            "communities": [community_item(user, community, c2s.is_joined(user, community)) for community in communities],
            "children": [_topic_item(user, child) for child in node['children']]}


def _feed_read(actor, scope: str):
    """The owner of a feed or topic read, or the redirect or refusal answering in their place (G12)."""
    actor = actor.strip()
    if not is_activitypub_request():   # D177, as the outbox
        return redirect(url_for('activitypub.user_profile', actor=actor)), False
    user = local_actor_user(actor)
    if (refused := c2s.feeds_reader_refused(user, scope)) is not None:
        return refused, False
    return user, True


def _feed_list(actor, address_of, page_of):
    user, ok = _feed_read(actor, 'read:follows')
    if not ok:
        return user
    address = address_of(user)
    context = default_context() + [c2s_terms(user)]
    if 'page' not in request.args:
        return _owner_collection({"@context": context, "type": "OrderedCollection", "id": address,
                                  "first": f"{address}?page=true"})
    rows, cursor, more = page_of(user, c2s.page_after(), OUTBOX_PAGE_SIZE)
    document = {"@context": context, "type": "OrderedCollectionPage",
                "id": f"{address}?page=true" + (f"&max_id={cursor}" if cursor is not None else ''),
                "partOf": address, "orderedItems": [feed_item(user, feed) for feed in rows]}
    if more:
        document['next'] = f"{address}?page=true&max_id={rows[-1].id}"
    return _owner_collection(document)


@bp.route('/u/<actor>/feeds/own', methods=['GET'])
def user_feeds(actor):
    """The feeds the owner made or subscribed to (G3), by title."""
    return _feed_list(actor, feeds_url, c2s_feeds.own_feeds_page)


@bp.route('/u/<actor>/feeds/all', methods=['GET'])
def user_feed_directory(actor):
    """The feeds this server lists for the owner (G3), by title."""
    return _feed_list(actor, feed_directory_url, c2s_feeds.feed_directory_page)


def _posts_collection(user, address: str, page_of):
    """K5's collection of posts, or its page, for a feed's or a topic's posts (G4, G6)."""
    context = default_context() + [c2s_terms(user)]
    if 'page' not in request.args:
        return _owner_collection({"@context": context, "type": "OrderedCollection", "id": address,
                                  "first": f"{address}?page=true"})
    rows, cursor, more = page_of()
    document = {"@context": context, "type": "OrderedCollectionPage",
                "id": f"{address}?page=true" + (f"&max_id={cursor}" if cursor is not None else ''),
                "partOf": address, "orderedItems": _listed(user, 'posts', rows)}
    if more:
        document['next'] = f"{address}?page=true&max_id={status_id(rows[-1])}"
    return _owner_collection(document)


@bp.route('/u/<actor>/feeds/<int:feed_id>', methods=['GET'])
def user_feed_posts(actor, feed_id):
    """A feed's posts as the owner is shown them (G4), newest first; 404 for one they may not read."""
    user, ok = _feed_read(actor, 'read:statuses')
    if not ok:
        return user
    feed = c2s_feeds.seen_feed(user, feed_id)
    if feed is None:
        abort(404)
    return _posts_collection(user, feed_posts_url(user, feed),
                             lambda: c2s.feed_posts_page(user, feed.id, OUTBOX_PAGE_SIZE))


@bp.route('/u/<actor>/topics', methods=['GET'])
def user_topics(actor):
    """The topic tree (G5), one page."""
    user, ok = _feed_read(actor, 'read:follows')
    if not ok:
        return user
    return _owner_collection({"@context": default_context() + [c2s_terms(user)], "type": "OrderedCollection",
                              "id": topics_url(user),
                              "orderedItems": [_topic_item(user, node) for node in c2s_feeds.topics()]})


@bp.route('/u/<actor>/topics/<int:topic_id>', methods=['GET'])
def user_topic_posts(actor, topic_id):
    """A topic's posts as the owner is shown them (G6), newest first; 404 for an id that names none."""
    user, ok = _feed_read(actor, 'read:statuses')
    if not ok:
        return user
    topic = c2s_feeds.seen_topic(topic_id)
    if topic is None:
        abort(404)
    return _posts_collection(user, topic_posts_url(user, topic),
                             lambda: c2s.topic_posts_page(user, topic.id, OUTBOX_PAGE_SIZE))


def _listed(user, place: str, rows: list) -> list[dict]:
    """`rows` as an owner read lists them, as the owner's keyword filters for `place` show them (spec
    2026-12-26-c2s-mutes-filters-design F8)."""
    return c2s_mutes.screened(user, place, rows, [readers_create(row, user) for row in rows])


def _sorted_posts(context: list, address: str, sort: str, community=None):
    """A sorted read of a community's posts or the joined communities' posts (spec 2026-12-24-c2s-sort-search-design
    R1, R4): the collection, naming its first page and the sorts, or a numbered page."""
    sorted_address = f"{address}?sort={sort}"
    if 'page' not in request.args:
        return _owner_collection({"@context": context, "type": "OrderedCollection", "id": sorted_address,
                                  "first": f"{sorted_address}&page=1", "sorts": list(c2s.POST_SORTS)})
    rows, number, more = c2s.sorted_posts_page(sort, OUTBOX_PAGE_SIZE, community)
    user = g.oauth_user
    document = {"@context": context, "type": "OrderedCollectionPage", "id": f"{sorted_address}&page={number}",
                "partOf": sorted_address,
                "orderedItems": _listed(user, 'posts' if community is not None else 'home', rows)}
    if more:
        document['next'] = f"{sorted_address}&page={number + 1}"
    return _owner_collection(document)


def _person_read(actor):
    """The owner and the person the `id` argument names, for P2-P4; a redirect or refusal response in place of the
    owner when the request is not their C2S read, and 404 for a person they may not see."""
    actor = actor.strip()
    if not is_activitypub_request():   # D177, as the outbox
        return redirect(url_for('activitypub.user_profile', actor=actor)), None
    user = local_actor_user(actor)
    if (refused := c2s.person_reader_refused(user)) is not None:   # P5
        return refused, None
    person = c2s.seen_person(request.args.get('id'))
    if person is None:
        abort(404)
    return user, person


@bp.route('/u/<actor>/person', methods=['GET'])
def user_person(actor):
    """A person as the owner is shown them (C2S stage 19, spec 2026-12-23-c2s-profiles-design P2)."""
    user, person = _person_read(actor)
    if person is None:
        return user
    return _owner_collection({"@context": default_context() + [c2s_terms(user)], **c2s.person_item(user, person)})


def _person_collection(user, address: str, page_of):
    """P3 and P4's collection, or its page: `page_of` gives the rows, the cursor and whether more remain."""
    context = default_context() + [c2s_terms(user)]
    if 'page' not in request.args:
        return _owner_collection({"@context": context, "type": "OrderedCollection", "id": address,
                                  "first": f"{address}&page=true"})
    rows, cursor, more = page_of()
    document = {"@context": context, "type": "OrderedCollectionPage",
                "id": f"{address}&page=true" + (f"&max_id={cursor}" if cursor is not None else ''),
                "partOf": address, "orderedItems": [readers_create(row, user) for row in rows]}
    if more:
        document['next'] = f"{address}&page=true&max_id={status_id(rows[-1])}"
    return _owner_collection(document)


@bp.route('/u/<actor>/person/posts', methods=['GET'])
def user_person_posts(actor):
    """A person's posts as the owner is shown them (P3), newest first."""
    user, person = _person_read(actor)
    if person is None:
        return user
    return _person_collection(user, person_posts_url(user, person),
                              lambda: c2s.person_posts_page(user, person, OUTBOX_PAGE_SIZE))


@bp.route('/u/<actor>/person/comments', methods=['GET'])
def user_person_comments(actor):
    """A person's comments as the owner is shown them (P4), newest first."""
    user, person = _person_read(actor)
    if person is None:
        return user
    return _person_collection(user, person_comments_url(user, person),
                              lambda: c2s.person_comments_page(user, person, OUTBOX_PAGE_SIZE))


@bp.route('/u/<actor>/media', methods=['POST'])
@require_oauth()
def post_user_media(actor):
    """An upload to the owner's `uploadMedia` (C2S stage 20, spec 2026-12-23-c2s-media-upload-design U3)."""
    return c2s_media.post_upload(local_actor_user(actor))


def _media_reader(actor):
    """The owner, for U2 and U4, or the refusal or redirect to answer instead."""
    actor = actor.strip()
    user = local_actor_user(actor)
    if (refused := c2s.media_reader_refused(user)) is not None:   # U10
        return None, refused
    return user, None


@bp.route('/u/<actor>/media', methods=['GET'])
def user_media(actor):
    """What an upload and a post may be (U2), to the owner."""
    user, refused = _media_reader(actor)
    return refused if user is None else c2s_media.limits_answer()


@bp.route('/u/<actor>/media/<int:file_id>', methods=['GET'])
def user_upload(actor, file_id):
    """One of the owner's uploads as its `Image` (U4)."""
    user, refused = _media_reader(actor)
    return refused if user is None else c2s_media.upload_answer(user, file_id)


# How many of a collection's items are unread (spec 2026-12-21-c2s-media-design M6), in stage 5's namespace (c2s_terms)
UNREAD_ITEMS_TERM = {'unreadItems': {'@id': 'c2s:unreadItems', '@type': 'xsd:nonNegativeInteger'}}


def timeline_item(user, address: str, entry) -> dict:
    """A timeline's entry as an activity (spec 2026-12-21-c2s-timelines-read-design T4): the Create of its post or
    comment, or, for a boost, the booster's Announce of the post, holding the post itself."""
    if entry.kind != 'boost':
        return readers_create(entry.reply or entry.post, user)
    return {"id": f"{address}#boost-{entry.row_id}", "type": "Announce",
            "actor": reader_media.person_inline(entry.booster, reader_media.reader_base(user)),   # media M3
            "published": ap_datetime(entry.at), "object": readers_create(entry.post, user)['object']}


@bp.route('/u/<actor>/timelines/<any(following, local, federated, communities):collection>', methods=['GET'])
def user_timeline(actor, collection):
    """One of the website's timelines, or the posts of the communities on the owner's front page, as an owner read
    (C2S stage 16, spec 2026-12-21-c2s-timelines-read-design T2-T5), newest first."""
    actor = actor.strip()
    if not is_activitypub_request():   # D177, as the outbox
        return redirect(url_for('activitypub.user_profile', actor=actor))
    user = local_actor_user(actor)
    if (refused := c2s.timelines_reader_refused(user)) is not None:   # T8
        return refused
    address = timeline_url(user, collection)
    context = default_context() + [c2s_terms(user)]
    sort = request.args.get('sort') if collection == 'communities' else None   # R1: the timelines take none
    if sort is not None:
        if sort not in c2s.POST_SORTS:
            return c2s.unknown('sort')
        return _sorted_posts(context, address, sort)
    if 'page' not in request.args:
        collection_document = {"@context": context, "type": "OrderedCollection", "id": address,
                               "first": f"{address}?page=true"}
        if collection == 'communities':
            collection_document['sorts'] = list(c2s.POST_SORTS)   # R4
        return _owner_collection(collection_document)
    if collection == 'communities':
        rows, cursor, more = c2s.joined_posts_page(user, OUTBOX_PAGE_SIZE)
        items = _listed(user, 'home', rows)
        older = status_id(rows[-1]) if more else None
    else:   # the website's timelines take the home feed's filters, as its front page
        entries, cursor, older = c2s.timeline_page(user, collection, OUTBOX_PAGE_SIZE)
        items = c2s_mutes.screened(user, 'home', [entry.reply or entry.post for entry in entries],
                                   [timeline_item(user, address, entry) for entry in entries])
    document = {"@context": context, "type": "OrderedCollectionPage",
                "id": f"{address}?page=true" + (f"&max_id={cursor}" if cursor is not None else ''),
                "partOf": address, "orderedItems": items}
    if older is not None:
        document['next'] = f"{address}?page=true&max_id={older}"
    return _owner_collection(document)


@bp.route('/u/<actor>/tube/<any(trending, recent, subscriptions, local):collection>', methods=['GET'])
def user_tube(actor, collection):
    """One of Tube's lists as an owner read (T6, T7): videos and audio, in the website's order, in numbered pages."""
    actor = actor.strip()
    if not is_activitypub_request():
        return redirect(url_for('activitypub.user_profile', actor=actor))
    user = local_actor_user(actor)
    if (refused := c2s.timelines_reader_refused(user)) is not None:
        return refused
    address = tube_url(user, collection)
    context = default_context() + [c2s_terms(user)]
    if 'page' not in request.args:
        return _owner_collection({"@context": context, "type": "OrderedCollection", "id": address,
                                  "first": f"{address}?page=1"})
    posts, number, more = c2s.tube_page(user, collection, OUTBOX_PAGE_SIZE)
    items = [readers_create(post, user) for post in posts]
    for post, item in zip(posts, items):
        item['object'].update(c2s.watch_details(user, post))
    items = c2s_mutes.screened(user, 'posts', posts, items)
    document = {"@context": context, "type": "OrderedCollectionPage", "id": f"{address}?page={number}",
                "partOf": address, "orderedItems": items}
    if more:
        document['next'] = f"{address}?page={number + 1}"
    return _owner_collection(document)


@bp.route('/u/<actor>/posts/<int:post_id>/comments', methods=['GET'])
def user_post_comments(actor, post_id):
    """A post's comments as the owner is shown them (C2S stage 7, spec 2026-12-20-c2s-comments-read-design C2-C5):
    depth first, each level oldest first, in numbered pages; 404 for a post they may not open."""
    actor = actor.strip()
    if not is_activitypub_request():   # D177: a browser goes to the post's page
        return redirect(url_for('activitypub.post_ap', post_id=post_id))
    user = local_actor_user(actor)
    if (refused := c2s.comments_reader_refused(user)) is not None:   # C5
        return refused
    post = c2s.seen_post(user, post_id)
    if post is None:
        abort(404)
    address = comments_url(user, post)
    sort = request.args.get('sort')
    if sort is not None and sort not in c2s.COMMENT_SORTS:   # R2
        return c2s.unknown('sort')
    thread = c2s.post_thread(user, post, sort or 'old')
    extra = f"&sort={sort}" if sort is not None else ''
    if 'page' not in request.args:   # the collection names its first page and lists nothing itself (C2)
        document = {"type": "OrderedCollection", "id": address + (f"?sort={sort}" if sort is not None else ''),
                    "totalItems": len(thread), "first": f"{address}?page=1{extra}",
                    "sorts": list(c2s.COMMENT_SORTS), "defaultSort": c2s.default_comment_sort(user)}   # R4
    else:
        document = paged_outbox(address, len(thread),
                                lambda offset, limit: _listed(user, 'comments', thread[offset:offset + limit]),
                                extra)
    document['@context'] = default_context() + [c2s_terms(user)]
    return _owner_collection(document)


@bp.route('/u/<actor>/conversations', methods=['GET'])
def user_conversations(actor):
    """The owner's direct message conversations (C2S stage 11, spec 2026-12-20-c2s-messages-design M2, M3), the newest
    activity first; `with` names one person's (M6)."""
    actor = actor.strip()
    if not is_activitypub_request():   # M7: a browser goes to the website's chat
        return redirect(url_for('chat.chat_home'))
    user = local_actor_user(actor)
    if (refused := c2s.messages_reader_refused(user)) is not None:
        return refused
    address = conversations_url(user)
    context = default_context() + [c2s_terms(user)]
    if 'page' not in request.args:
        return _owner_collection({"@context": default_context() + [{**c2s_terms(user), **UNREAD_ITEMS_TERM}],
                                  "type": "OrderedCollection", "id": address,
                                  "first": f"{address}?page=true",
                                  "unreadItems": c2s.unread_conversations_count(user)})   # media M6
    this_page = f"{address}?page=true"
    if 'with' in request.args:
        rows, more = c2s.conversation_with(user, request.args['with']), False
        this_page += f"&with={quote(request.args['with'], safe='')}"
    else:
        rows, cursor, more = c2s.conversations_page(user, OUTBOX_PAGE_SIZE)
        this_page += f"&max_id={cursor}" if cursor is not None else ''
    document = {"@context": context, "type": "OrderedCollectionPage", "id": this_page, "partOf": address,
                "orderedItems": [c2s.conversation_item(user, row) for row in rows]}
    if more:
        document['next'] = f"{address}?page=true&max_id={rows[-1].id}"
    return _owner_collection(document)


@bp.route('/u/<actor>/blocked', methods=['GET'])
def user_blocked(actor):
    """The people the owner blocks (C2S stage 12, spec 2026-12-20-c2s-block-report-design B2; FEP-c648), for them
    alone."""
    actor = actor.strip()
    if not is_activitypub_request():   # a browser goes to the website's own list
        return redirect(url_for('user.user_settings_filters'))
    user = local_actor_user(actor)
    if (refused := c2s.blocked_reader_refused(user)) is not None:
        return refused
    address = blocked_url(user)
    context = default_context() + [c2s_terms(user)]
    if 'page' not in request.args:
        return _owner_collection({"@context": context, "type": "OrderedCollection", "id": address,
                                  "first": f"{address}?page=true"})
    items, cursor, last, more = c2s.blocked_page(user, OUTBOX_PAGE_SIZE)
    document = {"@context": context, "type": "OrderedCollectionPage",
                "id": f"{address}?page=true" + (f"&max_id={cursor}" if cursor is not None else ''),
                "partOf": address, "orderedItems": items}
    if more:
        document['next'] = f"{address}?page=true&max_id={last}"
    return _owner_collection(document)


# F2, F6: each list's term, and the scope that reads it (spec 2026-12-26-c2s-mutes-filters-design §4.5a)
_MUTES_SCOPES = {'blockedCommunities': 'read:blocks', 'blockedServers': 'read:blocks', 'blockedWebsites': 'read:blocks',
                 'muted': 'read:mutes', 'filters': 'read:filters'}
_MUTES_PATHS = {path.removeprefix('blocked/'): term for term, path in MUTES_TERMS.items()}
_MUTES_LAST_PAGE = 1000


@bp.route('/u/<actor>/blocked/<any(communities, servers, websites):mutes_list>', methods=['GET'])
@bp.route('/u/<actor>/<any(muted, filters):mutes_list>', methods=['GET'])
def user_mutes(actor, mutes_list):
    """The owner's blocks of communities, servers or websites, the people they mute, or their keyword filters (C2S
    stage 27, spec 2026-12-26-c2s-mutes-filters-design F2, F6), for them alone, the latest first, in numbered pages."""
    actor = actor.strip()
    if not is_activitypub_request():   # a browser goes to the website's own page
        return redirect(url_for('user.user_settings_filters'))
    user = local_actor_user(actor)
    term = _MUTES_PATHS[mutes_list]
    if bearer_credentials(request.headers.get('Authorization')) is None:
        return c2s.invalid_token()
    if (refused := c2s.owner_reader_refused(user, _MUTES_SCOPES[term], 'blocks, mutes and filters')) is not None:
        return refused
    address = mutes_url(user, term)
    context = default_context() + [c2s_terms(user)]
    if 'page' not in request.args:
        return _owner_collection({"@context": context, "type": "OrderedCollection", "id": address,
                                  "first": f"{address}?page=1"})
    number = c2s_mutes.requested_page(_MUTES_LAST_PAGE)
    if term == 'filters':
        items, more = c2s_mutes.filters_page(user, number, OUTBOX_PAGE_SIZE)
    else:
        base = reader_media.reader_base(user)
        items, more = c2s_mutes.list_page(user, term, number, OUTBOX_PAGE_SIZE,
                                          lambda community: community_item(user, community, c2s.is_joined(user, community)),
                                          lambda person: c2s.participant(person, base))
    document = {"@context": context, "type": "OrderedCollectionPage", "id": f"{address}?page={number}",
                "partOf": address, "orderedItems": items}
    if more and number < _MUTES_LAST_PAGE:
        document['next'] = f"{address}?page={number + 1}"
    return _owner_collection(document)


@bp.route('/u/<actor>/filters/<int:filter_id>', methods=['GET'])
def user_filter(actor, filter_id):
    """One of the owner's keyword filters (F6), for them alone; 404 for any other."""
    actor = actor.strip()
    if not is_activitypub_request():
        return redirect(url_for('user.user_settings_filters'))
    user = local_actor_user(actor)
    if bearer_credentials(request.headers.get('Authorization')) is None:
        return c2s.invalid_token()
    if (refused := c2s.owner_reader_refused(user, 'read:filters', 'blocks, mutes and filters')) is not None:
        return refused
    row = c2s_mutes.own_filter(user, f'{mutes_url(user, "filters")}/{filter_id}')
    if row is None:
        abort(404)
    return _owner_collection({"@context": default_context() + [c2s_terms(user)], **c2s_mutes.filter_item(user, row)})


@bp.route('/u/<actor>/conversations/<int:conversation_id>', methods=['GET'])
def user_conversation(actor, conversation_id):
    """One conversation's messages (M4, M5), newest first; 404 for one the owner is not in."""
    actor = actor.strip()
    if not is_activitypub_request():
        return redirect(url_for('chat.chat_home', conversation_id=conversation_id))
    user = local_actor_user(actor)
    if (refused := c2s.messages_reader_refused(user)) is not None:
        return refused
    conversation = member_conversation(conversation_id)
    if conversation is None:
        abort(404)
    context = default_context() + [c2s_terms(user)]
    if 'page' not in request.args:
        return _owner_collection({"@context": context, **c2s.conversation_item(user, conversation)})
    address = conversation_url(user, conversation.id)
    rows, cursor, more = c2s.messages_page(conversation, OUTBOX_PAGE_SIZE)
    document = {"@context": context, "type": "OrderedCollectionPage",
                "id": f"{address}?page=true" + (f"&max_id={cursor}" if cursor is not None else ''),
                "partOf": address, "orderedItems": [c2s.message_item(user, row) for row in rows]}
    if more:
        document['next'] = f"{address}?page=true&max_id={rows[-1].id}"
    return _owner_collection(document)


@bp.route('/u/<actor>/featured_tags', methods=['GET'])
def user_featured_tags(actor):
    """R7: the hashtags a local person features, as Mastodon's featuredTags collection."""
    actor = actor.strip()
    if not is_activitypub_request():   # D177, as user_outbox above
        return redirect(url_for('activitypub.user_profile', actor=actor))
    user = local_actor_user(actor)
    return whole_collection(featured_collections.collection_url(user, featured_collections.TAGS_COLLECTION),
                            featured_collections.featured_tag_items(user))


@bp.route('/u/<actor>/endorsements', methods=['GET'])
def user_endorsements(actor):
    """R7: the accounts a local person features, by actor id, as Mastodon's endorsements collection."""
    actor = actor.strip()
    if not is_activitypub_request():   # D177, as user_outbox above
        return redirect(url_for('activitypub.user_profile', actor=actor))
    user = local_actor_user(actor)
    return whole_collection(featured_collections.collection_url(user, featured_collections.ENDORSEMENTS_COLLECTION),
                            featured_collections.endorsement_items(user))


def whole_collection(collection_id: str, items: list):
    """An OrderedCollection served whole, unpaged: for a short, bounded list."""
    resp = jsonify({"@context": default_context() + [FEATURED_CONTEXT_TERMS], "type": "OrderedCollection",
                    "id": collection_id, "totalItems": len(items), "orderedItems": items})
    resp.content_type = ap_media_type()
    resp.headers.set('Cache-Control', AP_CACHE_COLLECTION)
    resp.headers.set('Vary', 'Accept')
    return resp


def comment_ap_refusal(reply: PostReply):
    """The response that refuses an ActivityPub fetch of local `reply` (or of its count collections), or None to
    serve it. comment_ap's checks, in their order, held here so the comment and its collections cannot diverge."""
    if reply.local_only or owned_elsewhere(reply):
        abort(404)   # a local-only comment does not exist to other servers, another of our domains' not on this one
    if reply.community.local_only or reply.community.private:
        abort(403)
    if reply.visibility not in OPEN_VISIBILITIES and not followers_entitled(reply):
        abort(404)
    if reply.deleted:
        return tombstone_response(reply.ap_id, 'Note', private=not is_open(reply))
    return None


@bp.route('/comment/<int:comment_id>', methods=['GET', 'HEAD'])
def comment_ap(comment_id):
    reply = db.session.get(PostReply, comment_id) or abort(404)
    if is_activitypub_request():
        if reply.local_only:
            abort(404)   # before the redirect: a local-only comment's own URL is not given out either
        if not reply.is_local():
            return redirect(reply.ap_id, code=301)
        refusal = comment_ap_refusal(reply)
        if refusal is not None:
            return refusal
        reply_data = comment_model_to_json(reply) if request.method == 'GET' else []
        if request.method == 'GET' and not is_open(reply):   # S6: who it is for, as send_reply pushed it
            addressed_as_pushed(reply_data, reply)
        resp = jsonify(reply_data)
        resp.content_type = ap_media_type()
        ap_content_headers(resp, reply)
        resp.headers.set('Link', f'<{object_base(reply)}/comment/{reply.id}>; rel="alternate"; type="text/html"')
        return resp
    else:
        return post_routes.continue_discussion(reply.post.id, comment_id)


@bp.route('/comment/<int:comment_id>/<any(likes, dislikes):collection>', methods=['GET'])
def comment_count_collection_ap(comment_id, collection):
    # GET only (D192). Only a local comment advertises these ids, as post_count_collection_ap.
    if not is_activitypub_request():
        return redirect(url_for('activitypub.comment_ap', comment_id=comment_id))
    reply = db.session.get(PostReply, comment_id) or abort(404)
    if not reply.is_local():
        abort(404)
    refusal = comment_ap_refusal(reply)
    if refusal is not None:
        return refusal
    return count_collection_response(comment_count_collections(reply)[collection], reply)


def former_type_of_post(post: Post) -> str:
    """The ActivityStreams type `post` was federated as, for its Tombstone's formerType (S3.3). Delegates to
    post_to_page so the two can never disagree: a poll without an end time or an event without a start goes out
    as a Page, and its Tombstone says so."""
    return post_to_page(post)['type']


def tombstone_response(ap_id: str, former_type: str, private: bool = False):
    """410 Gone with an ActivityPub Tombstone for deleted content.

    `private` is for a non-public object, whose Tombstone only an entitled signer sees (S6): a shared cache must not
    keep it, or it would tell the next, unsigned requester that the object existed."""
    resp = jsonify({'@context': default_context(), 'id': ap_id, 'type': 'Tombstone', 'formerType': former_type})
    resp.status_code = 410
    resp.content_type = ap_media_type()
    if private:
        resp.headers.update(PRIVATE_HEADERS)
    return resp


def pushed_addressing(obj) -> dict:
    """The to, cc and interactionPolicy send_post or send_reply gave `obj`, a local followers-only post or comment.

    The recipients are found as the push found them -- a reply's parent author, then the users it Mentions -- but
    only among actors stored here: answering a GET never fetches."""
    if isinstance(obj, PostReply):
        parent = db.session.get(PostReply, obj.parent_id) if obj.parent_id else obj.post
        recipients = shared_pages.reply_recipients(obj, parent, allow_fetch=False)
    else:
        recipients = shared_pages.mentioned_users(obj, allow_fetch=False)
    return followers_only_addressing(obj.author, federated_mentions(recipients))


def pushed_addressees(obj) -> list[str]:
    """Everyone a local followers-only post or comment was pushed to: the author's followers and its cc (S6)."""
    return addressees_of(pushed_addressing(obj))


def followers_entitled(obj) -> bool:
    """True when this GET's signer may see `obj`, a local author's followers-only post or comment (S6).

    Ruling R-FETCHEQPUSH: whoever was pushed it may fetch it -- an accepted follower or a signer on a follower's
    host, a user it answers or Mentions, or a signer on that user's host."""
    return (obj.visibility == VISIBILITY_FOLLOWERS and obj.author.is_local() and
            audience_entitles(pushed_addressees(obj), signed_requester_actor(), local_actor=obj.author))


def addressed_as_pushed(document: dict, obj) -> dict:
    """`document`, a non-public post or comment served to an entitled signer (S6), addressed as send_post or
    send_reply pushed it: the same followers_only_addressing, with no community audience and nothing Public, so a
    fetch can never tell a peer more, or other, than the push did."""
    document.update(pushed_addressing(obj))
    document.pop('audience', None)
    document.pop('searchableBy', None)
    return document


def stays_here(obj: Post | PostReply) -> bool:
    """Whether `obj` stays on this server: stamped local-only, under a post stamped so, or in a local-only or private
    community (spec 2026-12-20-c2s-outbox-local-only-design L3)."""
    post = obj if isinstance(obj, Post) else obj.post
    community = post.community
    return bool(obj.local_only or post.local_only or community.local_only or community.private)


def readers_create(obj, owner=None) -> dict:
    """The Create of `obj` as an owner's C2S read lists it (`_readers_create`); with the `owner` reading, its object
    names the address of its post's comments as they are shown them (spec 2026-12-20-c2s-comments-read-design C1)."""
    activity = _readers_create(obj)
    if owner is not None:
        activity['object']['comments'] = comments_url(owner, obj if isinstance(obj, Post) else obj.post)
        reader_media.for_reader(activity, obj, owner)   # spec 2026-12-21-c2s-media-design M2, M3, M5
        activity['object'].update(c2s.reader_state(obj, owner))   # spec 2026-12-24-c2s-votes-boosts-saves-design V1, B3, S1
    return activity


def _readers_create(obj) -> dict:
    """The Create of `obj` as an owner's C2S read lists it (spec 2026-12-19-c2s-inbox-read-design I4): an open object
    as the outbox always rendered it, unless it stays on this server (L3 of 2026-12-20-c2s-outbox-local-only-design):
    then to its community alone, never Public; a followers-only one never to Public and with no community audience
    on the object, a local one addressed as it was pushed, a remote one to its author's followers."""
    if is_open(obj):
        if not stays_here(obj):
            return create_activity_of(obj)
        document = post_to_page(obj) if isinstance(obj, Post) else comment_model_to_json(obj)
        document.update({'to': [obj.community.public_url()], 'cc': [],   # only the author approves a quote, as for a
                         'interactionPolicy': {'canQuote': {'automaticApproval': [obj.author.public_url()]}}})   # followers-only one
        document.pop('searchableBy', None)
        return create_activity_of(obj, document)
    document = post_to_page(obj) if isinstance(obj, Post) else comment_model_to_json(obj)
    if obj.author.is_local():
        return create_activity_of(obj, addressed_as_pushed(document, obj))
    document.update({'to': [obj.author.followers_url()], 'cc': []})
    document.pop('audience', None)
    document.pop('searchableBy', None)
    return create_activity_of(obj, document)


def ap_media_type() -> str:
    """The content type to serve an ActivityPub document as (interop C1 item 5).

    The AS2 JSON-LD form when the Accept header lists application/ld+json -- plain, or with the activitystreams
    profile -- at a higher q-value than application/activity+json, or without application/activity+json at all;
    else application/activity+json. The answer depends on Accept, so app/request_hooks.py adds `Vary: Accept` to
    any ActivityPub answer that lacks it."""
    ranges = accepted_media_ranges(request.headers.get('Accept', ''))
    ld = max((quality for media_type, params, quality in ranges
              if media_type == 'application/ld+json' and AS2_PROFILE in params.get('profile', AS2_PROFILE).split()),
             default=0.0)
    activity = max((quality for media_type, _params, quality in ranges if media_type == AP_MEDIA_TYPE), default=0.0)
    return AS2_LD_MEDIA_TYPE if ld > activity else AP_MEDIA_TYPE


def ap_content_headers(resp, obj):
    """Cache-Control and Vary for a served post or comment, or a post's replies or context collection.

    A non-public object is served only to an entitled signer (S6), so it is never stored by a shared cache. A public
    one is answered alike to every requester: an author's instance blocks no longer refuse its fetch (v1.8.10,
    449ffac0d), so it varies on Accept alone."""
    if not is_open(obj):
        resp.headers.update(PRIVATE_HEADERS)
        return
    resp.headers.set('Cache-Control', AP_CACHE_CONTENT)
    resp.headers.set('Vary', 'Accept')


@bp.route('/private_message/<int:message_id>')
def private_message_ap(message_id):
    """A DM's id (S3.5). Served only to a party to it: the recipient, or a signer on the recipient's host, which
    received it through its shared inbox. Anything else -- missing, deleted, not ours, not entitled -- is the
    same 404, so a refusal never confirms a message exists. HEAD is answered from this GET by Flask."""
    message = db.session.get(ChatMessage, message_id)
    sender_domain = owner_domain(message) if message is not None else None
    ours = sender_domain is not None and \
        message.ap_id == f"{federating_base(sender_domain)}/private_message/{message.id}"   # as chat_util names it
    if not is_activitypub_request():
        # a browser is sent on only by someone who may read the conversation; everyone else gets the AP refusal
        conversation = db.session.get(Conversation, message.conversation_id) if ours and message.conversation_id else None
        if (conversation is None or message.deleted or not current_user.is_authenticated
                or not (conversation.is_member(current_user) or user_access('read private messages', current_user.get_id()))):
            abort(404)
        return redirect(url_for('chat.chat_home', conversation_id=conversation.id))
    if not ours or message.deleted or message.recipient_id is None or owned_elsewhere(message):
        abort(404)
    recipient = db.session.get(User, message.recipient_id)
    # the sender is always local, so only the recipient (or its host) can be entitled
    if not audience_entitles([recipient.public_url()], signed_requester_actor()):
        abort(404)
    document = {'@context': default_context(), **chat_util.chat_message_ap_object(message, recipient)}
    resp = jsonify(document)
    resp.content_type = ap_media_type()
    resp.headers.update(PRIVATE_HEADERS)
    return resp


def post_ap_refusal(post: Post):
    """The response that refuses an ActivityPub fetch of `post` (or of its replies or context), or None to serve it.

    Visibility is checked before deletion so a Tombstone never confirms that a post existed somewhere the caller
    may not see."""
    if owned_elsewhere(post):
        abort(404)   # another of our domains' post is not on this one
    withheld = post_withheld_from_peers(post)   # a local-only post does not exist to other servers (404)
    if withheld is not None:
        abort(withheld)
    if post.visibility not in OPEN_VISIBILITIES and not followers_entitled(post):
        abort(404)
    if post.deleted:
        return tombstone_response(post.ap_id, former_type_of_post(post), private=not is_open(post))
    return None


@bp.route('/post/<int:post_id>/', methods=['GET', 'HEAD'])
def post_ap2(post_id):
    return redirect(url_for('activitypub.post_ap', post_id=post_id))


@bp.route('/post/<int:post_id>', methods=['GET', 'HEAD', 'POST'])
def post_ap(post_id):
    if (request.method == 'GET' or request.method == 'HEAD') and is_activitypub_request():
        post: Post = db.session.get(Post, post_id) or abort(404)
        if post.local_only:
            abort(404)   # before the redirect: a local-only post's own URL is not given out either
        if post.is_local():
            refusal = post_ap_refusal(post)
            if refusal is not None:
                return refusal
            if request.method == 'GET':
                post_data = post_to_page(post)
                post_data['@context'] = default_context()
                if not is_open(post):   # S6: who it is for, as send_post pushed it
                    addressed_as_pushed(post_data, post)
            else:  # HEAD request
                post_data = []
            resp = jsonify(post_data)
            resp.content_type = ap_media_type()
            ap_content_headers(resp, post)
            if post.slug:
                resp.headers.set('Link', f'<{object_base(post)}{post.slug}>; rel="alternate"; type="text/html"')
            else:
                resp.headers.set('Link', f'<{object_base(post)}/post/{post.id}>; rel="alternate"; type="text/html"')
            return resp
        else:
            return redirect(post.ap_id, code=301)
    else:
        block_honey_pot()
        return post_routes.show_post(post_id,
                         low_bandwidth=request.cookies.get('low_bandwidth', '0') == '1',
                         sort=request.args.get('sort', 'hot' if current_user.is_anonymous else current_user.default_comment_sort or 'hot'),
                         autoplay=request.args.get('autoplay', False))


@bp.route('/c/<community_name>/p/<int:post_id>/<slug>', methods=['GET', 'HEAD', 'POST'])
def post_nice(community_name, post_id, slug):
    return post_ap(post_id)


@bp.route('/post/<int:post_id>/replies', methods=['GET'])
def post_replies_ap(post_id):
    # GET only: Flask answers a HEAD itself by running this and dropping the body (D192)
    if is_activitypub_request():
        post = db.session.get(Post, post_id) or abort(404)
        refusal = post_ap_refusal(post)   # a local-only or private community's post is refused there (403)
        if refusal is not None:
            return refusal

        replies = post_replies_for_ap(post.id)
        replies_collection = {"type": "OrderedCollection", "totalItems": len(replies), "orderedItems": replies}
        replies_collection['@context'] = default_context()
        resp = jsonify(replies_collection)
        resp.content_type = ap_media_type()
        ap_content_headers(resp, post)
        return resp
    else:
        abort(400)


def count_collection_response(collection: dict, obj):
    """Serve the count-only collection an object embeds (interop C5), with the object's own cache headers."""
    resp = jsonify({'@context': default_context(), **collection})
    resp.content_type = ap_media_type()
    ap_content_headers(resp, obj)
    return resp


@bp.route('/post/<int:post_id>/<any(likes, dislikes, shares):collection>', methods=['GET'])
def post_count_collection_ap(post_id, collection):
    # GET only: Flask answers a HEAD itself (D192). Only a local post advertises these ids; a remote post's counts
    # live on its own server, and ours would be partial.
    if not is_activitypub_request():
        return redirect(url_for('activitypub.post_ap', post_id=post_id))
    post = db.session.get(Post, post_id) or abort(404)
    if not post.is_local():
        abort(404)
    refusal = post_ap_refusal(post)
    if refusal is not None:
        return refusal
    return count_collection_response(post_count_collections(post)[collection], post)


@bp.route('/post/<int:post_id>/context', methods=['GET'])
def post_ap_context(post_id):
    # D192, as post_replies_ap above
    if is_activitypub_request():
        post = db.session.get(Post, post_id) or abort(404)
        refusal = post_ap_refusal(post)   # as post_replies_ap
        if refusal is not None:
            return refusal
        replies = PostReply.query.filter_by(post_id=post_id, deleted=False).filter(
            PostReply.visibility.in_(OPEN_VISIBILITIES), PostReply.local_only.isnot(True)) \
            .order_by(PostReply.posted_at).limit(2000)
        urls = [reply.ap_id for reply in replies]
        urls = [post.ap_id] + urls
        replies_collection = {"type": "OrderedCollection", "totalItems": len(urls), "orderedItems": urls}
        replies_collection['@context'] = default_context()
        replies_collection['id'] = f'{post.public_url()}/context'
        replies_collection['name'] = post.title
        replies_collection['attributedTo'] = post.community.profile_id()
        replies_collection['audience'] = post.community.profile_id()

        resp = jsonify(replies_collection)
        resp.content_type = ap_media_type()
        ap_content_headers(resp, post)
        return resp
    else:
        abort(400)


@bp.route('/activities/<type>/<id>')
def activities_json(type, id):
    """A logged outbound activity, for whoever its own addressing entitles (security track S0.2).

    No @cache.cached: the answer depends on who signed the request. A refusal is the same 404 as a miss."""
    activity_id = f"{domain_base_url(current_storefront())}/activities/{type}/{id}"   # this domain's own
    activity = ActivityPubLog.query.filter_by(activity_id=activity_id).first()
    activity_json = json.loads(activity.activity_json) if activity and activity.activity_json else None
    if isinstance(activity_json, dict) and activity_json:
        addressees = addressees_of(activity_json)
        served = without_blind_addressing(activity_json)   # AS2 §7; a row logged before the Announce dropped them
        if audience_entitles(addressees, None):
            resp = jsonify(served)
            resp.content_type = ap_media_type()
            resp.headers['Cache-Control'] = AP_CACHE_CONTENT
            return resp
        actor_url = activity_json.get('actor')
        named_actor = find_actor_by_url(actor_url) if isinstance(actor_url, str) and actor_url else None
        # only OUR actor has followers we can enumerate; a stored remote one must not open rule 4
        local_actor = named_actor if named_actor and named_actor.is_local() else None
        if audience_entitles(addressees, signed_requester_actor(), local_actor):
            resp = jsonify(served)
            resp.content_type = ap_media_type()
            resp.headers.update(PRIVATE_HEADERS)
            return resp
    elif type == 'create' and (created := c2s.created_here(activity_id)) is not None:
        resp = jsonify(created)   # a C2S Create, served from its object (spec 2026-12-18-c2s-api-design §2.5)
        resp.content_type = ap_media_type()
        resp.headers['Cache-Control'] = AP_CACHE_CONTENT
        return resp
    # a refusal and a miss are indistinguishable, and neither may be cached
    resp = make_response('', 404)
    resp.headers['Cache-Control'] = AP_CACHE_MISS
    return resp


# Other instances can query the result of their POST to the inbox by using this endpoint. The ID of the activity they
# sent (minus the https:// on the front) is the id parameter. e.g. https://piefed.ngrok.app/activity_result/piefed.ngrok.app/activities/announce/EfjyZ3BE5SzQK0C
@bp.route('/activity_result/<path:id>')
def activity_result(id):
    activity = ActivityPubLog.query.filter_by(activity_id=f'https://{id}').first()
    if activity:
        if activity.result == 'success':
            return jsonify('Ok')
        else:
            # exception_message holds internal exception text; this route is unauthenticated
            return jsonify({'error': activity.result})
    else:
        abort(404)


def process_new_content(user, community, store_ap_json, request_json, announced):
    saved_json = request_json if store_ap_json else None
    id = request_json['id']
    if not announced:
        in_reply_to = request_json['object']['inReplyTo'] if 'inReplyTo' in request_json['object'] else None
        ap_id = request_json['object']['id']
        announce_id = None
        activity_json = request_json
    else:
        in_reply_to = request_json['object']['object']['inReplyTo'] if 'inReplyTo' in request_json['object']['object'] else None
        ap_id = request_json['object']['object']['id']
        announce_id = shorten_string(request_json['id'], 100)
        activity_json = request_json['object']

    # announce / create IDs that are too long will crash the app: they are stored as
    # Post.ap_create_id / PostReply.ap_create_id, both db.String(100). Truncate into a
    # shallow copy rather than writing back into request_json, which the caller owns and
    # still uses afterwards (announce_activity_to_followers forwards it to our followers).
    activity_json = {**activity_json, 'id': shorten_string(activity_json['id'], 100)}

    if community is None:
        # community was not found earlier - this means the incoming post is from a microblogging platform,
        # or (D24) a top-level episode from a Castopod podcast, which belongs in the podcast's own community.
        # Replies keep the existing routing (controller ruling P8).
        route = None if in_reply_to else podcast_route_for(user)
        if route is PODCAST_DROP:   # a banned podcast's episode is dropped, not leaked into microblogs
            log_incoming_ap(id, APLOG_CREATE, APLOG_IGNORED, saved_json, 'Podcast community is banned')
            return
        community = route or find_microblogging_community()

    if not in_reply_to:  # Creating a new post
        post = Post.get_by_ap_id(ap_id)
        if post:
            if activity_json['type'] == 'Create':
                log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json, 'Create processed after Update')
                return
            if user.id == post.user_id or post.community.is_moderator(user) or post.community.is_instance_admin(user):
                if can_create_post(user, community):
                    if update_post_from_activity(post, activity_json) is False:     # and nothing is relayed
                        log_incoming_ap(id, APLOG_UPDATE, APLOG_FAILURE, saved_json, 'Edit holds a blocked phrase')
                        return
                    log_incoming_ap(id, APLOG_UPDATE, APLOG_SUCCESS, saved_json)
                    # a followers-only body is never relayed to the community's followers, and relayed content is never re-broadcast
                    # C4: PeerTube Updates a Video for every view-count change; the old Video arm never announced them
                    if not announced and post.visibility in OPEN_VISIBILITIES and current_relay_id.get() is None \
                            and activity_json['object'].get('type') != 'Video':
                        announce_activity_to_followers(post.community, post.author, request_json)
                else:
                    log_incoming_ap(id, APLOG_UPDATE, APLOG_FAILURE, saved_json, 'User cannot create post in Community')
                return
            else:
                log_incoming_ap(id, APLOG_UPDATE, APLOG_FAILURE, saved_json, 'Edit attempt denied')
                return
        else:
            object_type = activity_json['object'].get('type')
            if object_type in MEDIA_OBJECT_TYPES:  # C4
                if activity_json['type'] == 'Update':  # PeerTube Updates videos often (views); only a Create creates
                    log_incoming_ap(id, APLOG_UPDATE, APLOG_IGNORED, saved_json, 'Update of unknown media object')
                    return
                if object_type in MEDIA_URL_KIND and media_url_from(activity_json['object'],
                                                                     MEDIA_URL_KIND[object_type]) is None:
                    log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json, 'Unacceptable media object')
                    return
            if can_create_post(user, community):
                try:
                    post = create_post(store_ap_json, community, activity_json, user, announce_id=announce_id)
                    if post:
                        # confirm that an Update didn't lose an async race with a Create
                        if activity_json['type'] == 'Update' and post.edited_at is None:
                            update_post_from_activity(post, activity_json)
                            log_incoming_ap(id, APLOG_UPDATE, APLOG_SUCCESS, saved_json)
                        else:
                            log_incoming_ap(id, APLOG_CREATE, APLOG_SUCCESS, saved_json)

                        if not announced and post.visibility in OPEN_VISIBILITIES and current_relay_id.get() is None:   # relayed content is never re-broadcast
                            announce_activity_to_followers(community, user, request_json)
                        return
                    else:  # The post was not allowed - send a 'Delete' to remove it from the remote instance
                        if community.is_local():
                            proactively_delete_content(community, ap_id)
                        log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json, 'Post creation refused')
                        return
                except TypeError:
                    current_app.logger.error('TypeError: ' + str(request_json))
                    log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json, 'TypeError. See log file.')
                    return
            else:
                if community.is_local():
                    proactively_delete_content(community, ap_id)
                log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json, 'User cannot create post in Community')
                return
    else:  # Creating a reply / comment
        reply = PostReply.get_by_ap_id(ap_id)
        if reply:
            if activity_json['type'] == 'Create':
                log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json, 'Create processed after Update')
                return
            if user.id == reply.user_id or reply.community.is_moderator(user) or reply.community.is_instance_admin(user):
                if can_create_post_reply(user, community):
                    if update_post_reply_from_activity(reply, activity_json) is False:  # and nothing is relayed
                        log_incoming_ap(id, APLOG_UPDATE, APLOG_FAILURE, saved_json, 'Edit holds a blocked phrase')
                        return
                    log_incoming_ap(id, APLOG_UPDATE, APLOG_SUCCESS, saved_json)
                    if not announced and reply.visibility in OPEN_VISIBILITIES and current_relay_id.get() is None:   # relayed content is never re-broadcast
                        announce_activity_to_followers(reply.community, reply.author, request_json)
                else:
                    log_incoming_ap(id, APLOG_UPDATE, APLOG_FAILURE, saved_json, 'User cannot create reply in Community')
                return
            else:
                log_incoming_ap(id, APLOG_UPDATE, APLOG_FAILURE, saved_json, 'Edit attempt denied')
                return
        else:
            if can_create_post_reply(user, community):
                try:
                    reply = create_post_reply(store_ap_json, community, in_reply_to, activity_json, user,
                                              announce_id=announce_id)
                    if reply:
                        # confirm that an Update didn't lose an async race with a Create
                        if activity_json['type'] == 'Update' and reply.edited_at is None:
                            update_post_reply_from_activity(reply, activity_json)
                            log_incoming_ap(id, APLOG_UPDATE, APLOG_SUCCESS, saved_json)
                        else:
                            log_incoming_ap(id, APLOG_CREATE, APLOG_SUCCESS, saved_json)

                        if not announced and reply.visibility in OPEN_VISIBILITIES and current_relay_id.get() is None:   # relayed content is never re-broadcast
                            announce_activity_to_followers(community, user, request_json)
                    else:  # The reply was not allowed - send a 'Delete' to remove it from the remote instance
                        # OR the reply might be a mastodon post - we should retrieve the parent post.
                        # we need a way to differentiate between rejected replies (because of blocking) or cases where
                        # a reply is coming in through mastodon.
                        if community.is_local():
                            proactively_delete_content(community, ap_id)
                        log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json, 'Reply creation refused')
                    return
                except TypeError:
                    current_app.logger.error('TypeError: ' + str(request_json))
                    log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json, 'TypeError. See log file.')
                    return
            else:
                # The reply was not allowed - send a 'Delete' to remove it from the remote instance
                if community.is_local():
                    proactively_delete_content(community, ap_id)

                log_incoming_ap(id, APLOG_CREATE, APLOG_FAILURE, saved_json, 'User cannot create reply in Community')
                return


def process_actor_update(user: User, actor_json: dict, id, saved_json):
    """Interop C1 item 2: apply a remote actor's pushed Update of itself at once, from the pushed document, so a
    new name, bio, inbox or rotated key takes effect now rather than at the daily refresh.

    The signed actor is the only identity: a document describing anyone else is refused, and so is one for a local
    actor. The task is called directly, not through refresh_user_profile, which outside debug defers it by up to
    ten seconds -- this already runs in the inbox worker, and the document needs no fetch."""
    if user.is_local():
        log_incoming_ap(id, APLOG_UPDATE, APLOG_FAILURE, saved_json, 'Update of a local actor refused')
        return
    if not names_actor(actor_json.get('id'), user):
        log_incoming_ap(id, APLOG_UPDATE, APLOG_FAILURE, saved_json, 'Update of another actor refused')
        return
    if not user.instance_id or not user.instance.online():   # the task's own guard: it would apply nothing
        log_incoming_ap(id, APLOG_UPDATE, APLOG_IGNORED, saved_json, 'Update of an actor on an offline instance')
        return
    # The task writes the user row through its own session (get_task_session), nested inside the inbox's. No row
    # lock is held here because nothing in dispatch writes the signer's row first; a change that did would deadlock
    refresh_user_profile_task(user.id, actor_json)
    log_incoming_ap(id, APLOG_UPDATE, APLOG_SUCCESS, saved_json)


def names_alias(target: User, old: User) -> bool:
    """Whether `target` lists `old` among its other accounts (`alsoKnownAs`): a local target from its stored
    aliases, a remote one from its actor document fetched now, as Mastodon checks a Move it receives."""
    if target.is_local():
        aliases = target.also_known_as or []
    else:
        document = remote_object_to_json(target.ap_profile_id, retry_delay=0)   # inbox: no sleep (D775)
        aliases = (document or {}).get('alsoKnownAs') or []
        if not isinstance(aliases, list):
            aliases = [aliases]
    return any(names_actor(_id_of(alias), old) for alias in aliases)


def process_account_move(user: User, move_json: dict, id, saved_json):
    """An account Move (Mastodon's account migration): the remote account `user` moved to `target`. Each local user
    who followed it follows the target instead.

    Accepted only from the account itself (object is the signer) and only when the target names it in `alsoKnownAs`
    -- the back-reference Mastodon requires, without which any account could claim another's followers."""
    if not isinstance(user, User) or user.is_local():
        log_incoming_ap(id, APLOG_MOVE, APLOG_FAILURE, saved_json, 'Account Move from a local or unknown actor refused')
        return
    if not names_actor(_id_of(move_json.get('object')), user):
        log_incoming_ap(id, APLOG_MOVE, APLOG_FAILURE, saved_json, 'Move of another account refused')
        return
    target_url = _id_of(move_json.get('target'))
    target = find_actor_or_create(target_url) if target_url else None
    if not isinstance(target, User) or target.id == user.id:
        log_incoming_ap(id, APLOG_MOVE, APLOG_FAILURE, saved_json, 'Account Move target not found')
        return
    if not names_alias(target, user):
        log_incoming_ap(id, APLOG_MOVE, APLOG_FAILURE, saved_json,
                        'Account Move refused: the target does not name the old account in alsoKnownAs')
        return
    moved = shared_user.move_account_followers(user, target)
    log_incoming_ap(id, APLOG_MOVE, APLOG_SUCCESS, saved_json,
                    f'{user.ap_id} moved to {target.ap_id or target.user_name}: {moved} local follows moved')


VOTE_ALREADY_CAST = 'Vote already cast'
# contracts §6: an Accept no follow request here matches (one answered twice, or one we never sent) was dropped unlogged
ACCEPT_OF_NO_REQUEST = 'Accept of a Follow this server holds no request for'


def process_upvote(user, store_ap_json, request_json, announced):
    saved_json = request_json if store_ap_json else None
    id = request_json['id']
    ap_id = request_json['object'] if not announced else request_json['object']['object']
    if not announced:
        emoji = request_json['content'] if 'content' in request_json else None
    else:
        emoji = request_json['object']['content'] if 'content' in request_json['object'] else None
    # a custom emoji: learn its image (custom_emoji), but only from the reactor's own server: a relay (an Announce)
    # could otherwise put its own image under the reactor's instance, so a relayed one is fetched from its origin
    if isinstance(emoji, str) and emoji.startswith(':'):
        if not announced:
            learn_emoji(request_json, user.instance_id)
        else:
            learn_relayed_reaction_emoji(request_json['object'], user, emoji, request_json.get('actor'))

    if isinstance(ap_id, dict) and 'id' in ap_id:
        ap_id = ap_id['id']
    liked = find_liked_object(ap_id)
    if liked is None:
        log_incoming_ap(id, APLOG_LIKE, APLOG_FAILURE, saved_json, 'Unfound object ' + ap_id)
        return
    if can_upvote(user, liked.community) and not instance_banned(user.instance.domain):
        if isinstance(liked, (Post, PostReply)) and user.id not in blocked_users(liked.author.id) and \
                votes_cast_today(user.id) < current_app.config['VOTE_QUOTA']:
            before = vote_state(liked, user)
            if before is not None and before[0] > 0 and (not emoji or emoji == before[1]):
                # contracts §6: a Like says what the vote is; only an Undo takes it back (Post.vote toggles)
                log_incoming_ap(id, APLOG_LIKE, APLOG_IGNORED, saved_json, VOTE_ALREADY_CAST)
                return
            liked.vote(user, 'upvote', emoji)
            after = vote_state(liked, user)
            if after is not None and after != before:   # R-UNDORELEASE: only a vote it made or changed (M3)
                mark_accepted(request_json, announced)
            log_incoming_ap(id, APLOG_LIKE, APLOG_SUCCESS, saved_json)
            if not announced and liked.visibility in OPEN_VISIBILITIES:  # as process_new_content (interop D7)
                announce_activity_to_followers(liked.community, user, request_json, can_batch=True)
        else:
            log_incoming_ap(id, APLOG_LIKE, APLOG_IGNORED, saved_json, 'Cannot upvote this')
    else:
        log_incoming_ap(id, APLOG_LIKE, APLOG_IGNORED, saved_json, 'Cannot upvote this')


def process_downvote(user, store_ap_json, request_json, announced):
    saved_json = request_json if store_ap_json else None
    id = request_json['id']
    ap_id = request_json['object'] if not announced else request_json['object']['object']
    if isinstance(ap_id, dict) and 'id' in ap_id:
        ap_id = ap_id['id']
    liked = find_liked_object(ap_id)
    if liked is None:
        log_incoming_ap(id, APLOG_DISLIKE, APLOG_FAILURE, saved_json, 'Unfound object ' + ap_id)
        return
    if can_downvote(user, liked.community, incoming=True) and not instance_banned(user.instance.domain):
        if isinstance(liked, (Post, PostReply)) and user.id not in blocked_users(liked.author.id) and \
                votes_cast_today(user.id) < current_app.config['VOTE_QUOTA']:
            before = vote_state(liked, user)
            if before is not None and before[0] < 0:   # as process_upvote: a second Dislike changes nothing
                log_incoming_ap(id, APLOG_DISLIKE, APLOG_IGNORED, saved_json, VOTE_ALREADY_CAST)
                return
            liked.vote(user, 'downvote', None)
            after = vote_state(liked, user)
            if after is not None and after != before:   # R-UNDORELEASE: only a vote it made or changed (M3)
                mark_accepted(request_json, announced)
            log_incoming_ap(id, APLOG_DISLIKE, APLOG_SUCCESS, saved_json)
            if not announced and liked.visibility in OPEN_VISIBILITIES:  # as process_new_content (interop D7)
                announce_activity_to_followers(liked.community, user, request_json, can_batch=True)
        else:
            log_incoming_ap(id, APLOG_DISLIKE, APLOG_IGNORED, saved_json, 'Cannot downvote this')
    else:
        log_incoming_ap(id, APLOG_DISLIKE, APLOG_IGNORED, saved_json, 'Cannot downvote this')


def process_poll_vote(user, store_ap_json, request_json, announced):
    saved_json = request_json if store_ap_json else None
    id = request_json['id']
    ap_id = request_json['object'] if not announced else request_json['object']['object']
    if 'choice_text' not in (request_json if not announced else request_json['object']):
        log_incoming_ap(id, APLOG_RATE, APLOG_FAILURE, saved_json, 'Poll vote has no choice_text')
        return
    choice_text = request_json['choice_text'] if not announced else request_json['object']['choice_text']
    if isinstance(ap_id, dict) and 'id' in ap_id:
        ap_id = ap_id['id']

    post = Post.get_by_ap_id(ap_id)
    if post is None:
        log_incoming_ap(id, APLOG_RATE, APLOG_FAILURE, saved_json, 'Unfound object ' + ap_id)
        return
    if not instance_banned(user.instance.domain):
        if not can_create_post_reply(user, post.community):  # PERM-2
            log_incoming_ap(id, APLOG_RATE, APLOG_FAILURE, saved_json, 'Not allowed to vote in this poll')
            return
        poll = db.session.get(Poll, post.id)
        choice = db.session.query(PollChoice).filter(PollChoice.choice_text == choice_text,
                                                     PollChoice.post_id == post.id).first()
        if choice:
            poll.vote_for_choice(choice.id, user.id)
            log_incoming_ap(id, APLOG_RATE, APLOG_SUCCESS, saved_json)
            if not announced and post.visibility in OPEN_VISIBILITIES:  # as process_new_content: no relay of a followers-only poll
                announce_activity_to_followers(post.community, user, request_json)
        else:
            log_incoming_ap(id, APLOG_RATE, APLOG_FAILURE, saved_json, 'Unfound poll choice ' + choice_text)
    else:
        log_incoming_ap(id, APLOG_RATE, APLOG_IGNORED, saved_json, 'Cannot rate this')


def process_question_answer(user, store_ap_json, request_json, announced):
    saved_json = request_json if store_ap_json else None
    id = request_json['id']
    ap_id = request_json['object'] if not announced else request_json['object']['object']
    if isinstance(ap_id, dict) and 'id' in ap_id:
        ap_id = ap_id['id']

    post_reply = PostReply.get_by_ap_id(ap_id)
    if post_reply is None:
        log_incoming_ap(id, APLOG_QA, APLOG_FAILURE, saved_json, 'Unfound object ' + ap_id)
        return
    if (not instance_banned(user.instance.domain)) and (post_reply.user_id == post_reply.post.user_id or post_reply.community.is_moderator(user) or post_reply.author.is_instance_admin()):
        with app_pkg.redis_client.lock(f"lock:post_reply:{post_reply.id}", timeout=10, blocking_timeout=6):
            post_reply.answer = True
            if post_reply.author.is_local():
                targets_data = {'gen': '0',
                                'post_id': post_reply.post_id,
                                'requestor_id': user.id,
                                'author_user_name': post_reply.author.display_name(),
                                'post_title': shorten_string(post_title_for(post_reply.post, post_reply.user_id), 100)}
                notify = Notification(title='Answer was chosen', url=post_reply.post.slug,
                                      user_id=post_reply.user_id,
                                      author_id=user.id, notif_type=NOTIF_ANSWER,
                                      subtype='answer_chosen',
                                      targets=targets_data)
                db.session.add(notify)
                post_reply.author.unread_notifications += 1
            db.session.commit()
        log_incoming_ap(id, APLOG_QA, APLOG_SUCCESS, saved_json)
        if not announced and post_reply.visibility in OPEN_VISIBILITIES:
            announce_activity_to_followers(post_reply.community, user, request_json)
    else:
        log_incoming_ap(id, APLOG_QA, APLOG_IGNORED, saved_json, 'Cannot set answer')


def may_moderate(community: Community, actor) -> bool:
    """The authority an inbound Add or Remove asks of its actor, and so does an Undo of either: a moderator of
    the community, or an admin of the community's instance (interop C1 item 3)."""
    return community.is_moderator(actor) or community.is_instance_admin(actor)


def _process_blocklist_announce(request_json, blocklist, id, saved_json):
    """An Announce(Add) or Announce(Remove) from a remote blocklist that some of our users subscribe to.

    The outer Announce was signed by the blocklist, so the inner activity is trusted as long as it is the
    blocklist's own and only changes that blocklist: its actor must be the blocklist and its target the
    blocklist's following collection. Anything else is refused before any account is looked up or fetched."""
    inner = request_json['object']
    if not isinstance(inner, dict):
        log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_FAILURE, saved_json, 'Blocklist Announce object is not an activity')
        return
    inner_type = inner.get('type')
    if inner_type not in ('Add', 'Remove'):
        log_incoming_ap(id, APLOG_ANNOUNCE, APLOG_IGNORED, saved_json, f'Unexpected {inner_type} from blocklist')
        return
    log_type = APLOG_ADD if inner_type == 'Add' else APLOG_REMOVE
    inner_actor = _id_of(inner.get('actor'))
    if not inner_actor or inner_actor.lower() != blocklist.ap_profile_id.lower():
        log_incoming_ap(id, log_type, APLOG_FAILURE, saved_json, 'Blocklist Add/Remove is not by the blocklist')
        return
    target_id = _id_of(inner.get('target'))
    if not target_id or not blocklist.ap_following_url \
            or target_id.lower() != blocklist.ap_following_url.lower():
        log_incoming_ap(id, log_type, APLOG_FAILURE, saved_json, 'Blocklist Add/Remove has wrong target')
        return
    object_id = _id_of(inner.get('object'))
    if not object_id:
        log_incoming_ap(id, log_type, APLOG_FAILURE, saved_json, 'Blocklist Add/Remove names no account')
        return
    blocked_user = find_actor_or_create_cached(object_id, create_if_not_found=inner_type == 'Add')
    if not blocked_user or not isinstance(blocked_user, User):
        log_incoming_ap(id, log_type, APLOG_FAILURE, saved_json, f'Could not find account {object_id}')
        return

    if inner_type == 'Add':
        shared_blocklist.add_to_blocklist(blocklist, blocked_user.id, federate=False)
    else:
        shared_blocklist.remove_from_blocklist(blocklist, blocked_user.id, federate=False)
    log_incoming_ap(id, log_type, APLOG_SUCCESS, saved_json)


def collection_ids(community: Community, collection: str) -> set[str]:
    """What an Add or Remove may name as `community`'s `featured` or `moderators` collection: the URL stored for it,
    and for a local community the id its Group document publishes (federation contracts §6: the API's
    create_community stores no `ap_moderators_url`, and no creation path an `ap_featured_url`, so a target naming the
    published collection was 'Unknown target')."""
    stored = community.ap_featured_url if collection == 'featured' else community.ap_moderators_url
    ids = {stored} if stored else set()
    if community.is_local():
        ids.add(community_collection_id(community, collection))
    return ids


def process_add(core_activity, user, community, feed, announced, id, saved_json, session, undo=False, relay=None):
    """An Add: make a moderator, sticky a post, or add a community to a feed.

    `undo` is set when this runs for an Undo of a Remove (interop C1 item 3). A target that is already in the
    added state is then a logged no-op, not a second write. `relay` is the activity a community of ours announces
    when this is done (relay_moderation): the Undo, for an Undo; the Add itself otherwise."""
    if not announced and not feed:
        community = find_community(core_activity)
    if feed and isinstance(core_activity.get('object'), dict) and 'id' in core_activity['object']:
        community_to_add = find_actor_or_create_cached(core_activity['object']['id'], community_only=True)
        # if community found or created - add the FeedItem and update Feed info
        if community_to_add and isinstance(community_to_add, Community):
            if undo and session.query(FeedItem).filter_by(feed_id=feed.id, community_id=community_to_add.id).first():
                log_incoming_ap(id, APLOG_ADD, APLOG_IGNORED, saved_json, 'Undo: community is already in feed')
                return
            feed_item = FeedItem(feed_id=feed.id, community_id=community_to_add.id)
            session.add(feed_item)
            feed.num_communities += 1
            session.commit()
            # also autosubscribe any feedmembers to the new community
            feed_members = session.query(FeedMember).filter_by(feed_id=feed.id).all()
            for fm in feed_members:
                fm_user = session.get(User, fm.user_id)
                if fm_user.id == feed.user_id:
                    continue
                if fm_user.is_local() and fm_user.feed_auto_follow:
                    # user is local so lets auto-subscribe them to the community
                    actor = actor_handle(community_to_add)   # its own domain: a worker has no storefront
                    community_subscribe.do_subscribe(actor, fm_user.id, joined_via_feed=True)
            log_incoming_ap(id, APLOG_ADD, APLOG_SUCCESS, saved_json)
        else:
            log_incoming_ap(id, APLOG_ADD, APLOG_FAILURE, saved_json, 'Cannot find community to add to feed')
    elif community:
        if community.is_gone():   # interop C1 item 10: read-only, moderator changes included
            log_incoming_ap(id, APLOG_ADD, APLOG_IGNORED, saved_json, GROUP_DELETED_MESSAGE)
            return
        if not may_moderate(community, user):
            log_incoming_ap(id, APLOG_ADD, APLOG_FAILURE, saved_json, 'Does not have permission')
            return
        if not isinstance(core_activity.get('target'), str):
            log_incoming_ap(id, APLOG_ADD, APLOG_FAILURE, saved_json, 'Add has no target')
            return
        target = core_activity['target']
        if not community.ap_featured_url:
            community.ap_featured_url = community.ap_profile_id + '/featured'
        featured_urls = collection_ids(community, 'featured')
        moderators_urls = collection_ids(community, 'moderators')
        if target.lower() in {url.lower() for url in featured_urls}:
            post = Post.get_by_ap_id(core_activity['object'])
            # The featured collection holds only this community's posts: one elsewhere is not found here
            if post and post.community_id == community.id:
                if undo and post.sticky:
                    log_incoming_ap(id, APLOG_ADD, APLOG_IGNORED, saved_json, 'Undo: post is already sticky')
                    return
                post.sticky = True
                session.commit()
                log_incoming_ap(id, APLOG_ADD, APLOG_SUCCESS, saved_json)
                relay_moderation(community, user, relay or core_activity, announced)
            else:
                log_incoming_ap(id, APLOG_ADD, APLOG_FAILURE, saved_json,
                                'Cannot find: ' + core_activity['object'])
            return
        if target in moderators_urls:
            new_mod = find_actor_or_create_cached(core_activity['object'])
            if new_mod:
                existing_membership = session.query(CommunityMember).filter_by(community_id=community.id,
                                                                      user_id=new_mod.id).first()
                if undo and existing_membership and existing_membership.is_moderator:
                    log_incoming_ap(id, APLOG_ADD, APLOG_IGNORED, saved_json, 'Undo: already a moderator')
                    return
                if existing_membership:
                    existing_membership.is_moderator = True
                else:
                    new_membership = CommunityMember(community_id=community.id, user_id=new_mod.id,
                                                     is_moderator=True)
                    session.add(new_membership)
                add_to_modlog('add_mod', actor=user, target_user=new_mod, community=community,
                              link_text=new_mod.display_name(), link=new_mod.link())
                session.commit()
                cache.delete_memoized(moderating_communities, new_mod.id)
                cache.delete_memoized(joined_communities, new_mod.id)
                cache.delete_memoized(community_moderators, community.id)
                cache.delete_memoized(moderating_communities_ids, new_mod.id)
                cache.delete_memoized(moderating_communities_ids_all_users)
                cache.delete_memoized(Community.moderators, community)
                log_incoming_ap(id, APLOG_ADD, APLOG_SUCCESS, saved_json)
                relay_moderation(community, user, relay or core_activity, announced)
            else:
                log_incoming_ap(id, APLOG_ADD, APLOG_FAILURE, saved_json,
                                'Cannot find: ' + core_activity['object'])
            return
        log_incoming_ap(id, APLOG_ADD, APLOG_FAILURE, saved_json, 'Unknown target for Add')
    else:
        log_incoming_ap(id, APLOG_ADD, APLOG_FAILURE, saved_json, 'Add: cannot find community or feed')


def process_remove(core_activity, user, community, feed, announced, id, saved_json, session, undo=False, relay=None):
    """A Remove: demote a moderator, unsticky a post, or take a community out of a feed.

    `undo` is set when this runs for an Undo of an Add (interop C1 item 3). A target that is already in the
    removed state is then a logged no-op. A feed's Remove (Undo or not) of a community it does not list is a
    logged no-op too: its auto-unsubscribe loop does not run for it. `relay` is as process_add's."""
    if not announced and not feed:
        community = find_community(core_activity)
    if feed and isinstance(core_activity.get('object'), dict) and 'id' in core_activity['object']:
        community_to_remove = find_actor_or_create_cached(core_activity['object']['id'], community_only=True)
        # if community found or created - remove the FeedItem and update Feed info
        if community_to_remove and isinstance(community_to_remove, Community):
            feed_item = session.query(FeedItem).filter_by(feed_id=feed.id,
                                                 community_id=community_to_remove.id).first()
            if feed_item:
                session.delete(feed_item)
                feed.num_communities -= 1
                session.commit()
                log_incoming_ap(id, APLOG_REMOVE, APLOG_SUCCESS, saved_json)
            else:
                # A community the feed never listed was never joined through this removal: undo no join for it
                log_incoming_ap(id, APLOG_REMOVE, APLOG_IGNORED, saved_json, 'Community is not in feed')
                return
            # also auto-unsubscribe any feedmembers from the community
            # who have feed_auto_leave enabled
            feed_members = session.query(FeedMember).filter_by(feed_id=feed.id).all()
            for fm in feed_members:
                fm_user = session.get(User, fm.user_id)
                if fm_user.id == feed.user_id:
                    continue
                if fm_user.is_local() and fm_user.feed_auto_leave:
                    subscription = community_membership(fm_user, community_to_remove)
                    cm = session.query(CommunityMember).filter_by(user_id=fm_user.id,
                                                         community_id=community_to_remove.id).first()
                    if subscription != SUBSCRIPTION_OWNER and cm and cm.joined_via_feed:
                        # Undo the Follow
                        if not community_to_remove.is_local():  # this is a remote community, so activitypub is needed
                            if not community_to_remove.instance.gone_forever:
                                follow_id = activity_id('follow', fm_user)
                                # D89 (owner ruling): the original Follow's id, for every peer rather than only ovo.st
                                join_request = session.query(CommunityJoinRequest).filter_by(user_id=fm_user.id,
                                                                                    community_id=community_to_remove.id).first()
                                if join_request:
                                    follow_id = activity_id('follow', fm_user, join_request.uuid)
                                undo_id = activity_id('undo', fm_user)
                                follow = {'actor': fm_user.public_url(),
                                          'to': [community_to_remove.public_url()],
                                          'object': community_to_remove.public_url(), 'type': 'Follow',
                                          'id': follow_id}
                                undo_follow = {'actor': fm_user.public_url(),
                                               'to': [community_to_remove.public_url()], 'type': 'Undo',
                                               'id': undo_id, 'object': follow}
                                send_post_request(community_to_remove.ap_inbox_url, undo_follow,
                                                  fm_user.private_key, fm_user.public_url() + '#main-key',
                                                  timeout=10)

                        session.query(CommunityMember).filter_by(user_id=fm_user.id,
                                                                 community_id=community_to_remove.id).delete()
                        session.query(CommunityJoinRequest).filter_by(user_id=fm_user.id,
                                                                      community_id=community_to_remove.id).delete()
                        # Only decrement subscriptions_count for local users (ap_id == None)
                        if fm_user.ap_id is None:
                            community_to_remove.subscriptions_count -= 1
                        # Only decrement total_subscriptions_count for local communities
                        if community_to_remove.is_local():
                            community_to_remove.total_subscriptions_count -= 1
                        session.commit()
                        log_incoming_ap(id, APLOG_REMOVE, APLOG_SUCCESS, saved_json,
                                        f'{fm_user.user_name} auto-unfollowed {community_to_remove.ap_public_url} during a feed/remove')
        else:
            log_incoming_ap(id, APLOG_REMOVE, APLOG_FAILURE, saved_json, 'Cannot find community to remove from feed')
    elif community:
        if community.is_gone():   # interop C1 item 10: read-only, moderator changes included
            log_incoming_ap(id, APLOG_REMOVE, APLOG_IGNORED, saved_json, GROUP_DELETED_MESSAGE)
            return
        if not may_moderate(community, user):
            log_incoming_ap(id, APLOG_REMOVE, APLOG_FAILURE, saved_json, 'Does not have permission')
            return
        if not isinstance(core_activity.get('target'), str):
            log_incoming_ap(id, APLOG_REMOVE, APLOG_FAILURE, saved_json, 'Remove has no target')
            return
        target = core_activity['target']
        if not community.ap_featured_url:
            community.ap_featured_url = community.ap_profile_id + '/featured'
        featured_urls = collection_ids(community, 'featured')
        moderators_urls = collection_ids(community, 'moderators')
        if target.lower() in {url.lower() for url in featured_urls}:
            post = Post.get_by_ap_id(core_activity['object'])
            # The featured collection holds only this community's posts: one elsewhere is not found here
            if post and post.community_id == community.id:
                if undo and not post.sticky:
                    log_incoming_ap(id, APLOG_REMOVE, APLOG_IGNORED, saved_json, 'Undo: post is not sticky')
                    return
                post.sticky = False
                session.commit()
                log_incoming_ap(id, APLOG_REMOVE, APLOG_SUCCESS, saved_json)
                relay_moderation(community, user, relay or core_activity, announced)
            else:
                log_incoming_ap(id, APLOG_REMOVE, APLOG_FAILURE, saved_json,
                                'Cannot find: ' + core_activity['object'])
            return
        if target in moderators_urls:
            old_mod = find_actor_or_create_cached(core_activity['object'])
            if old_mod:
                existing_membership = session.query(CommunityMember).filter_by(community_id=community.id,
                                                                      user_id=old_mod.id).first()
                if undo and not (existing_membership and existing_membership.is_moderator):
                    log_incoming_ap(id, APLOG_REMOVE, APLOG_IGNORED, saved_json,
                                    'Undo: an owner, not a moderator; Remove does not change ownership'
                                    if existing_membership and existing_membership.is_owner
                                    else 'Undo: not a moderator')
                    return
                # The web keeps a community's last owner (remove_mod_from_community) and a Remove never changes
                # ownership; nor may it leave an ownerless local community with nobody to moderate it. A remote
                # community's moderator list mirrors its origin, so it is not guarded here
                if community.is_local() and existing_membership and existing_membership.is_moderator \
                        and not existing_membership.is_owner \
                        and session.query(CommunityMember.user_id).filter(
                            CommunityMember.community_id == community.id, CommunityMember.user_id != old_mod.id,
                            or_(CommunityMember.is_owner == True, CommunityMember.is_moderator == True),
                            CommunityMember.is_banned == False).first() is None:
                    log_incoming_ap(id, APLOG_REMOVE, APLOG_FAILURE, saved_json,
                                    'Remove refused: it would leave the community with no moderators')
                    return
                if existing_membership:
                    existing_membership.is_moderator = False
                    session.commit()
                    cache.delete_memoized(moderating_communities, old_mod.id)
                    cache.delete_memoized(joined_communities, old_mod.id)
                    cache.delete_memoized(community_moderators, community.id)
                    cache.delete_memoized(moderating_communities_ids, old_mod.id)
                    cache.delete_memoized(moderating_communities_ids_all_users)
                    cache.delete_memoized(Community.moderators, community)
                    log_incoming_ap(id, APLOG_REMOVE, APLOG_SUCCESS, saved_json)
                    add_to_modlog('remove_mod', actor=user, target_user=old_mod, community=community,
                                  link_text=old_mod.display_name(), link=old_mod.link())
                    relay_moderation(community, user, relay or core_activity, announced)
            else:
                log_incoming_ap(id, APLOG_REMOVE, APLOG_FAILURE, saved_json,
                                'Cannot find: ' + core_activity['object'])
            return
        log_incoming_ap(id, APLOG_REMOVE, APLOG_FAILURE, saved_json, 'Unknown target for Remove')
    else:
        log_incoming_ap(id, APLOG_REMOVE, APLOG_FAILURE, saved_json, 'Remove: cannot find community or feed')


# Private Messages, for both Create / ChatMessage (PieFed / Lemmy), and Create / Note (Mastodon, NodeBB)
# returns True if Create / Note was a PM (irrespective of whether the chat was successful)
def process_chat(user, store_ap_json, core_activity, session):
    saved_json = core_activity if store_ap_json else None
    id = core_activity['id']
    # A Page or Note reaches here through the Create/Update arm's fallback; label the row by what arrived (D130)
    log_type = APLOG_CHATMESSAGE if core_activity['object']['type'] == 'ChatMessage' else APLOG_CREATE
    sender = session.get(User, user.id)
    recipient_ap_id = None

    # activity['object']['to'] must exist in the activity
    if 'to' in core_activity['object']:
        if isinstance(core_activity['object']['to'], str):
            # activity['object']['to'] is a sole string
            # jsonld arrays can be represented by the value alone to indicate the only element
            recipient_ap_id = core_activity['object']['to']
        elif isinstance(core_activity['object']['to'], list) and len(core_activity['object']['to']) > 0:
            # activity['object']['to'] is an array with at least 1 element
            recipient_ap_id = core_activity['object']['to'][0]
        
    # A Note or Page reaches here only as the Create/Update arm's fallback, and a False return sends it on to be
    # processed as content, which logs its own outcome: a decline is a failure only for a ChatMessage (P3)
    declined_chat = log_type == APLOG_CHATMESSAGE

    if recipient_ap_id == None:
        if declined_chat:
            log_incoming_ap(id, log_type, APLOG_FAILURE, saved_json, 'Chat recipient is invalid')
        return False
        
    recipient = find_actor_or_create_cached(recipient_ap_id)
    if recipient and recipient.is_local():
        recipient = session.get(User, recipient.id)  # for some reason find_actor_or_create_cached was giving me a user from the wrong DB session, causing an exception later on.
        if sender.created_very_recently():
            log_incoming_ap(id, log_type, APLOG_FAILURE, saved_json, 'Sender is too new')
            return True
        elif recipient.has_blocked_user(sender.id) or recipient.has_blocked_instance(sender.instance_id):
            log_incoming_ap(id, log_type, APLOG_FAILURE, saved_json, 'Sender blocked by recipient')
            return True
        elif recipient.accept_private_messages is None or recipient.accept_private_messages == 0:
            log_incoming_ap(id, log_type, APLOG_FAILURE, saved_json, 'Recipient has turned off PMs')
            return True
        elif recipient.accept_private_messages == 1:
            log_incoming_ap(id, log_type, APLOG_FAILURE, saved_json, 'Recipient only accepts local PMs')
            return True
        elif recipient.accept_private_messages == 2 and (sender.instance is None or not sender.instance.trusted):
            log_incoming_ap(id, log_type, APLOG_FAILURE, saved_json, 'Sender from untrusted instance')
            return True
        else:
            if not isinstance(core_activity['object'].get('content'), str):
                log_incoming_ap(id, log_type, APLOG_FAILURE, saved_json, f"{core_activity['object']['type']} has no content")
                return True
            if not isinstance(core_activity['object'].get('id'), str):
                log_incoming_ap(id, log_type, APLOG_FAILURE, saved_json, f"{core_activity['object']['type']} has no id")
                return True
            blocked_phrases_list = blocked_phrases()
            if core_activity['object']['content']:
                for blocked_phrase in blocked_phrases_list:
                    if blocked_phrase in core_activity['object']['content']:
                        log_incoming_ap(id, log_type, APLOG_FAILURE, saved_json,
                                        f'Blocked because phrase {blocked_phrase}')
                        return True
            # Find existing conversation to add to
            existing_conversation = Conversation.find_existing_conversation(recipient=recipient, sender=sender)
            if not existing_conversation:   # a request, unless the recipient follows the sender (spec §6)
                existing_conversation = membership.start_conversation(sender, recipient)
            # Save ChatMessage to DB
            encrypted = core_activity['object']['encrypted'] if 'encrypted' in core_activity['object'] else None
            # the Markdown source, when the sender gave one as a non-empty string; else the HTML content is sanitised
            source = core_activity['object'].get('source')
            markdown_source = source.get('content') if isinstance(source, dict) else None
            if not isinstance(markdown_source, str):
                markdown_source = None
            updated_message = session.query(ChatMessage).filter_by(ap_id=core_activity['object']['id']).first()
            if updated_message and (updated_message.sender_id != sender.id or updated_message.recipient_id != recipient.id):
                log_incoming_ap(id, APLOG_CHATMESSAGE, APLOG_FAILURE, saved_json, 'Message belongs to a different sender or recipient')
                return True
            emoji = remote_emoji(core_activity['object'], sender.instance_id, session)   # custom_emoji
            if not updated_message:
                new_message = ChatMessage(sender_id=sender.id, recipient_id=recipient.id,
                                          conversation_id=existing_conversation.id,
                                          encrypted=encrypted,
                                          ap_id=core_activity['object']['id'])
                if markdown_source:
                    new_message.body = markdown_source
                    new_message.body_html = markdown_to_html(markdown_source, allow_img=False, emoji=emoji)
                else:
                    new_message.body_html = allowlist_html(core_activity['object']['content'], emoji=emoji)
                    new_message.body = html_to_text(core_activity['object']['content'])
                session.add(new_message)
                existing_conversation.updated_at = utcnow()
                session.commit()
                chat_util.attach_files(new_message, chat_util.incoming_pictures(core_activity['object'].get('attachment')))

                notification_text = 'New message from '
                message_id = new_message.id
            else:
                if markdown_source:
                    updated_message.body = markdown_source
                    updated_message.body_html = markdown_to_html(markdown_source, allow_img=False, emoji=emoji)
                else:
                    updated_message.body_html = allowlist_html(core_activity['object']['content'], emoji=emoji)
                    updated_message.body = html_to_text(core_activity['object']['content'])
                updated_message.read = False
                existing_conversation.updated_at = utcnow()
                session.commit()

                notification_text = 'Updated message from '
                message_id = updated_message.id

            membership.message_sent(existing_conversation.id, sender.id)
            publish_sse_event(f"messages:{recipient.id}", json.dumps({'conversation': existing_conversation.id}))
            if membership.notifies(existing_conversation.id, recipient.id):   # not a request of theirs, nor muted
                targets_data = {'gen': '0', 'conversation_id': existing_conversation.id, 'message_id': message_id}
                notify = Notification(title=shorten_string(notification_text + sender.display_name()),
                                      url=f'/chat/{existing_conversation.id}#message_{message_id}',
                                      user_id=recipient.id,
                                      author_id=sender.id, notif_type=NOTIF_MESSAGE, subtype='chat_message',
                                      targets=targets_data)
                session.add(notify)
                recipient.unread_notifications += 1
            existing_conversation.read = False
            session.commit()
            log_incoming_ap(id, log_type, APLOG_SUCCESS, saved_json)

        return True

    if declined_chat:
        log_incoming_ap(id, log_type, APLOG_FAILURE, saved_json, 'ChatMessage target is not local')
    return False


# ---- Feeds ----

@bp.route('/f/<actor>')
@bp.route('/f/<actor>/<feed_owner>', methods=['GET'])
def feed_profile(actor, feed_owner=None):
    """ Requests to this endpoint can be for a JSON representation of the feed, or an HTML rendering of it.
        The two types of requests are differentiated by the header """
    actor = actor.strip()
    if feed_owner is not None:
        feed_owner = feed_owner.strip()
        actor = actor + '/' + feed_owner
    if '@' in actor and is_activitypub_request():
        # don't provide activitypub info for remote communities
        abort(400)
    actor = actor.lower()  # the canonical name, so the document's id is the stored one whatever the caller's casing
    feed: Feed = actor_to_feed(actor)
    if feed is not None:
        if is_activitypub_request():
            # a local-only feed does not exist to other servers, a feed is its own domain's, and a private one answers
            # as one nobody holds: no AP client is a member (task 7, the oracle parked in task 4)
            if feed_local_only(feed) or owned_elsewhere(feed) or not feed.public:
                abort(404)
            base = f'{owner_base(feed)}/f/{actor}'
            actor_data = {"@context": default_context(),
                          "type": "Feed",
                          "id": base,
                          "name": feed.title,
                          "sensitive": True if feed.nsfw or feed.nsfl else False,
                          "preferredUsername": actor,
                          "inbox": f"{base}/inbox",
                          "outbox": f"{base}/outbox",
                          "followers": f"{base}/followers",
                          "following": f"{base}/following",
                          "moderators": f"{base}/moderators",
                          "attributedTo": f"{base}/moderators",
                          "url": base,
                          "publicKey": {
                              "id": f"{base}#main-key",
                              "owner": base,
                              "publicKeyPem": feed.public_key
                          },
                          "endpoints": {
                              "sharedInbox": f"{owner_base(feed)}/inbox"
                          },
                          "published": ap_datetime(feed.created_at),
                          "updated": ap_datetime(feed.last_edit),
                          }
            if feed.description_html:
                actor_data["summary"] = feed.description_html
                actor_data['source'] = {'content': feed.description, 'mediaType': 'text/markdown'}
            if feed.icon_id is not None:
                icon_image = feed.icon_image()
                if icon_image.startswith('http'):
                    actor_data["icon"] = {
                        "type": "Image",
                        "url": feed.icon_image()
                    }
                else:
                    actor_data["icon"] = {
                        "type": "Image",
                        "url": f"{owner_base(feed)}{feed.icon_image()}"
                    }
            if feed.image_id is not None:
                header_image = feed.header_image()
                if header_image.startswith('http'):
                    actor_data["image"] = {
                        "type": "Image",
                        "url": feed.header_image()
                    }
                else:
                    actor_data["image"] = {
                        "type": "Image",
                        "url": f"{owner_base(feed)}{feed.header_image()}"
                    }
            actor_data['childFeeds'] = []
            # a local-only account's feed can be a child of a federated one; its URL is not given out
            for child_feed in feed.children.filter(federating_feed_clause()).all():
                actor_data['childFeeds'].append(child_feed.ap_profile_id)
            resp = jsonify(actor_document(actor_data))
            resp.content_type = ap_media_type()
            resp.headers.set('Cache-Control', AP_CACHE_ACTOR)
            resp.headers.set('Vary', 'Accept')
            resp.headers.set('Link',
                             f'<{base}>; rel="alternate"; type="text/html"')
            return resp
        else:  # browser request - return html
            if not feed_readable_by(feed, current_user.id if current_user.is_authenticated else None):
                abort(404)   # as for a feed nobody holds, before show_feed's own decorators answer (task 7)
            return feed_routes.show_feed(feed)
    else:
        abort(404)


@bp.route('/f/<actor>/inbox', methods=['POST'])
def feed_inbox(actor):
    return shared_inbox()


@bp.route('/f/<actor>/outbox', methods=['GET'])
def feed_outbox(actor):
    # every AP actor has to have an /outbox
    # but I dont think it makes sense to have the Add/Remove activities in a list
    # for a Feed, so for now this will just be the same as the /following collection
    actor = actor.strip()
    # D177, as user_outbox above
    if not is_activitypub_request():
        return redirect(url_for('activitypub.feed_profile', actor=actor))
    if '@' in actor:
        # don't provide activitypub info for remote feeds
        abort(400)
    else:
        feed: Feed = actor_to_feed(actor)

    # unknown feed - 404 rather than crashing on feed.public below; a local-only feed is unknown there too, and a
    # private one answers as one nobody holds (task 7)
    if feed is None or feed_local_only(feed) or owned_elsewhere(feed) or not feed.public:
        abort(404)

    # the feed's communities, newest item first, withholding local-only and private ones
    listed = db.session.query(Community).join(FeedItem, FeedItem.community_id == Community.id).filter(
        FeedItem.feed_id == feed.id, Community.local_only.isnot(True), Community.private.isnot(True),
        federating_clause(Community))
    ordered = listed.order_by(desc(FeedItem.id))
    # D185 (owner ruling): an OrderedCollection, as community_outbox is; paged as it is (D173)
    result = paged_outbox(feed.ap_outbox_url, listed.count(),
                          lambda offset, limit: [c.public_url() for c in ordered.offset(offset).limit(limit).all()])
    resp = jsonify(result)
    resp.content_type = ap_media_type()
    resp.headers.set('Cache-Control', AP_CACHE_COLLECTION)
    resp.headers.set('Vary', 'Accept')
    return resp


@bp.route('/f/<actor>/following', methods=['GET'])
def feed_following(actor):
    actor = actor.strip()
    # D177, as user_outbox above
    if not is_activitypub_request():
        return redirect(url_for('activitypub.feed_profile', actor=actor))
    if '@' in actor:
        # don't provide activitypub info for remote feeds
        abort(400)
    else:
        feed: Feed = actor_to_feed(actor)

    # unknown feed - 404 rather than crashing on feed.public below; a local-only feed is unknown there too, and a
    # private one answers as one nobody holds (task 7)
    if feed is None or feed_local_only(feed) or owned_elsewhere(feed) or not feed.public:
        abort(404)

        # get the feed items
    feed_items = db.session.query(FeedItem).filter_by(feed_id=feed.id).order_by(desc(FeedItem.id)).all()
    # make the ap data json
    items = []
    for fi in feed_items:
        c = db.session.get(Community, fi.community_id)
        if c.local_only or c.private or community_local_only(c):
            continue
        items.append(c.public_url())
    result = {
        "@context": default_context(),
        "id": feed.ap_following_url,
        "type": "Collection",
        "totalItems": len(items),
        "items": items
    }
    resp = jsonify(result)
    resp.content_type = ap_media_type()
    resp.headers.set('Cache-Control', AP_CACHE_COLLECTION)
    resp.headers.set('Vary', 'Accept')
    return resp


@bp.route('/f/<actor>/moderators', methods=['GET'])
def feed_moderators_route(actor):
    actor = actor.strip()
    # D177, as user_outbox above
    if not is_activitypub_request():
        return redirect(url_for('activitypub.feed_profile', actor=actor))
    if '@' in actor:
        # don't provide activitypub info for remote feeds
        abort(400)
    else:
        feed: Feed = actor_to_feed(actor)
    # D1394. Two of the five AP feed endpoints checked `public` and two did not;
    # this one named its owner and `/followers` counted its members. A private
    # feed is private at all five, and answers as one nobody holds (task 7).
    if feed is not None and (feed_local_only(feed) or owned_elsewhere(feed) or not feed.public):
        abort(404)   # as feed_profile
    if feed is not None:
        # currently feeds only have the one owner, but lets make this a list in case we want to
        # expand that in the future
        # D170: a feed whose user_id is null or dangling has no owner to list
        owner = db.session.get(User, feed.user_id) if feed.user_id is not None else None
        moderators = [owner] if owner is not None else []
        moderators_data = {
            "@context": default_context(),
            "type": "OrderedCollection",
            "id": f"{owner_base(feed)}/f/{actor.lower()}/moderators",  # D184: canonical, whatever the caller's casing
            "totalItems": len(moderators),
            "orderedItems": []
        }

        for moderator in moderators:
            moderators_data['orderedItems'].append(moderator.public_url())  # D183: as community_moderators_route

        resp = jsonify(moderators_data)
        resp.content_type = ap_media_type()
        resp.headers.set('Cache-Control', AP_CACHE_COLLECTION)
        resp.headers.set('Vary', 'Accept')
        return resp
    else:
        abort(404)


@bp.route('/f/<actor>/followers', methods=['GET'])
def feed_followers(actor):
    actor = actor.strip()
    # D177, as user_outbox above
    if not is_activitypub_request():
        return redirect(url_for('activitypub.feed_profile', actor=actor))
    if '@' in actor:
        # don't provide activitypub info for remote feeds
        abort(400)
    else:
        feed: Feed = actor_to_feed(actor)
        # D1394, as feed_moderators_route above
        if feed is not None and (feed_local_only(feed) or owned_elsewhere(feed) or not feed.public):
            abort(404)   # as feed_profile
        if feed is not None:
            result = {
                "@context": default_context(),
                "id": f'{owner_base(feed)}/f/{actor.lower()}/followers',  # D184, as feed_moderators_route
                "type": "Collection",
                # a local-only member does not exist to other servers
                "totalItems": db.session.query(FeedMember).join(User, User.id == FeedMember.user_id).filter(
                    FeedMember.feed_id == feed.id, federating_clause(User)).count(),
                "items": []  # D175: intended (owner ruling) - a real count, but the member list is private
            }
            resp = jsonify(result)
            resp.content_type = ap_media_type()
            resp.headers.set('Cache-Control', AP_CACHE_COLLECTION)
            resp.headers.set('Vary', 'Accept')
            return resp
        else:
            abort(404)


# blocklists
def _blocklists_federate_here():
    """404 unless the request came in on the primary domain, the one blocklists are named on (Blocklist.public_url):
    another of our domains serves no blocklist document, and a local-only one (the onion) none at all."""
    if not federating_storefront().is_primary:
        abort(404)


def _served_blocklist_or_404(actor: str) -> Blocklist:
    _blocklists_federate_here()
    return _local_blocklist_or_404(actor)


@bp.route('/b/<actor>', methods=['GET'])
def blocklist_profile(actor):
    """ Requests to this endpoint can be for a JSON representation of the blocklist, or an HTML rendering of it.
        The two types of requests are differentiated by the header """
    actor = actor.strip().lower()
    if '@' in actor:
        if is_activitypub_request():
            abort(400)  # don't provide activitypub info for remote blocklists
        blocklist: Blocklist = db.session.query(Blocklist).filter_by(ap_id=actor).first()
    else:
        blocklist: Blocklist = db.session.query(Blocklist).filter_by(machine_name=actor, ap_id=None).first()
    if blocklist is None:
        abort(404)

    if is_activitypub_request():
        _blocklists_federate_here()
        actor_url = blocklist.public_url()
        owner = db.session.get(User, blocklist.user_id)
        actor_data = {"@context": default_context(),
                      "type": "Blocklist",
                      "id": actor_url,
                      "name": blocklist.title,
                      "preferredUsername": blocklist.machine_name,
                      "inbox": f"{actor_url}/inbox",
                      "outbox": f"{actor_url}/outbox",
                      "followers": f"{actor_url}/followers",
                      "following": f"{actor_url}/following",
                      "moderators": f"{actor_url}/moderators",
                      "attributedTo": owner.public_url(),
                      "url": actor_url,
                      "publicKey": {
                          "id": f"{actor_url}#main-key",
                          "owner": actor_url,
                          "publicKeyPem": blocklist.public_key
                      },
                      "endpoints": {
                          "sharedInbox": f"{blocklist_base()}/inbox"
                      },
                      "published": ap_datetime(blocklist.created_at),
                      "updated": ap_datetime(blocklist.last_edit),
                      }
        if blocklist.description_html:
            actor_data["summary"] = blocklist.description_html
            actor_data['source'] = {'content': blocklist.description, 'mediaType': 'text/markdown'}
        resp = _activitypub_response(actor_data, max_age=5)
        resp.headers.set('Link', f'<{actor_url}>; rel="alternate"; type="text/html"')
        return resp
    else:  # browser request - return html
        return blocklist_routes.show_blocklist(blocklist)


@bp.route('/b/<actor>/inbox', methods=['POST'])
def blocklist_inbox(actor):
    return shared_inbox()


@bp.route('/b/<actor>/outbox', methods=['GET'])
def blocklist_outbox(actor):
    # every AP actor has to have an /outbox. Changes to the list are only sent to subscribers so this is always empty.
    blocklist = _served_blocklist_or_404(actor)
    return _activitypub_response({
        "@context": default_context(),
        "id": f"{blocklist.public_url()}/outbox",
        "type": "OrderedCollection",
        "totalItems": 0,
        "orderedItems": []
    })


@bp.route('/b/<actor>/following', methods=['GET'])
def blocklist_following(actor):
    # The accounts that are on the blocklist
    blocklist = _served_blocklist_or_404(actor)
    blocked_users = db.session.query(User).join(BlocklistItem, BlocklistItem.user_id == User.id).\
        filter(BlocklistItem.blocklist_id == blocklist.id)
    # no account this domain hides (a local-only one): another server is told of none of them
    blocked_users = without_hidden_here(blocked_users, User, True).order_by(desc(BlocklistItem.id)).all()
    items = [u.public_url() for u in blocked_users]
    return _activitypub_response({
        "@context": default_context(),
        "id": blocklist.ap_following_url,
        "type": "Collection",
        "totalItems": len(items),
        "items": items
    })


@bp.route('/b/<actor>/moderators', methods=['GET'])
def blocklist_moderators_route(actor):
    blocklist = _served_blocklist_or_404(actor)
    # currently blocklists only have the one owner, but lets make this a list in case we want to expand that in the future
    moderators = [db.session.get(User, blocklist.user_id)]
    return _activitypub_response({
        "@context": default_context(),
        "type": "OrderedCollection",
        "id": f"{blocklist.public_url()}/moderators",
        "totalItems": len(moderators),
        "orderedItems": [moderator.public_url() for moderator in moderators]
    })


@bp.route('/b/<actor>/followers', methods=['GET'])
def blocklist_followers(actor):
    blocklist = _served_blocklist_or_404(actor)
    return _activitypub_response({
        "@context": default_context(),
        "id": f'{blocklist.public_url()}/followers',
        "type": "Collection",
        "totalItems": db.session.query(BlocklistMember).filter_by(blocklist_id=blocklist.id).count(),
        "items": []
    }, max_age=15)


@bp.route('/activitypub/externalInteraction', methods=['GET'])
def activitypub_external_interaction():
    """The "subscribe from your own instance" hand-off: a caller names a community by
    uri and is redirected to its page, where Join is a form (D994 sibling).

    D1399. Both arms fell off the end of the function and returned None, which Flask
    answers with
    `TypeError: The view function for 'activitypub.activitypub_external_interaction'
    did not return a valid response` -- a 500 for a missing `uri` and a 500 for a uri
    that names no community, on an endpoint that takes no login. The same shape as the
    `else: abort(404)` that `feed_moderators_route` and `feed_followers` were given.

    404 for both: the parameter names something this instance can resolve, or it names
    nothing.
    """
    uri = request.args.get('uri')
    if not uri:
        abort(404)
    community = find_actor_or_create_cached(uri, community_only=True)
    if not community or not isinstance(community, Community):
        abort(404)
    # The community page, where Join is a CSRF-checked form (D994 sibling)
    return redirect(f'/c/{community.link()}')


@bp.route('/quote_boost_auth')
def quote_boost_auth():
    """The `result` URL of a FEP-044f Accept: a peer dereferences it to check that a
    quote really was authorised here.

    D1399. It checked nothing it asserts. Two failures, both measured:

        GET /quote_boost_auth?stamp=abc
            ValueError: substring not found          -- `stamp.index(';')`, and the
            guard above rules out only an ABSENT stamp, so `?stamp=` raised too
        GET /quote_boost_auth?stamp=https://evil.test/p/1;https://evil.test/p/2
            200  {"type": "QuoteAuthorization",
                  "interactionTarget": "https://evil.test/p/1",
                  "attributedTo": "https://test.piefed.local"}

    That second one is this instance telling a peer it authorised a quote of a post it
    does not host, for a caller who invented both halves of the stamp. The condition
    `process_quote_boost` (app/activitypub/util.py:4100) checks before it ever issues
    one of these URLs -- the quoted object exists here AND its author is local -- was
    not carried in the stamp and not re-checked, so the authorisation asserted a fact
    nobody had established.

    R205 (owner ruling) closed the residual that needed a table: `process_quote_boost`
    records each QuoteRequest it Accepts as a QuoteAuthorization, and this answers only
    for a recorded one, so naming any local post beside any remote one is a 404.
    """
    stamp = request.args.get('stamp')
    # `not stamp`, not `stamp is None`: an empty parameter passed the old test and
    # reached `stamp.index(';')`.
    if not stamp:
        return abort(404)
    # `partition`, which cannot raise, and then BOTH halves are required -- which is
    # also what refuses a stamp with no separator at all, since `partition` gives it
    # an empty right half. A separate `';' not in stamp` test above this one would be
    # unkillable: every input it rejects, this rejects one line later.
    local_post_id, _, remote_post_id = stamp.partition(';')
    if not local_post_id or not remote_post_id:
        return abort(404)
    # The same question `process_quote_boost` asked before issuing this URL. Without
    # it the endpoint signed off on posts this instance has never seen.
    quoted = Post.get_by_ap_id(local_post_id)
    if quoted is None:
        quoted = PostReply.get_by_ap_id(local_post_id)
    if quoted is None or quoted.author is None or not quoted.author.is_local():
        return abort(404)
    if not is_open(quoted):     # Amendment B (S7.4): its canQuote names only the author
        return abort(404)
    approved = {'post_id': quoted.id} if isinstance(quoted, Post) else {'post_reply_id': quoted.id}
    if QuoteAuthorization.query.filter_by(quoting_uri=remote_post_id, **approved).first() is None:
        return abort(404)
    response_payload = {
        '@context': [
            'https://www.w3.org/ns/activitystreams',
            {
                'gts': 'https://gotosocial.org/ns#',
                'QuoteAuthorization': {
                    '@id': 'https://w3id.org/fep/044f#QuoteAuthorization',
                    '@type': '@id',
                },
                'interactingObject': {
                    '@id': 'gts:interactingObject',
                },
                'interactionTarget': {
                    '@id': 'gts:interactionTarget',
                },
            },
        ],
        'id': owner_base(quoted) + '/quote_boost_auth?stamp=' + urllib.parse.quote(local_post_id, safe='') + ';' + urllib.parse.quote(remote_post_id, safe=''),
        'type': 'QuoteAuthorization',
        'attributedTo': owner_base(quoted),
        'interactionTarget': local_post_id,
        'interactingObject': remote_post_id,
    }
    response = make_response(response_payload)
    response.headers['Content-Type'] = ap_media_type()
    return response
