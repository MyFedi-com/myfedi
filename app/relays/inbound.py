"""Relay traffic in the inbox: telling a relay's delivery from ordinary traffic, answering the Follow handshake, and
choosing what relayed content is kept."""
from cryptography.exceptions import UnsupportedAlgorithm
from flask import current_app
from sqlalchemy import func

from app.extensions import celery, db
from app.activitypub.signature import (POST_REQUIRED, HttpSignature, VerificationError, request_key_id,
                                      verify_refreshing_key)
from app.activitypub.util import create_resolved_object, find_microblogging_community, log_incoming_ap
from app.activitypub.dedupe import claim_activity, release_activity
from app.activitypub.objects import host_of
from app.activitypub.fetch import remote_object_to_json
from app.constants import APLOG_ANNOUNCE, APLOG_CREATE, APLOG_DUPLICATE, APLOG_FAILURE, APLOG_FOLLOW, APLOG_IGNORED, APLOG_NOTYPE, APLOG_SUCCESS
from app.discovery.instance_answers import instance_actor_url
from app.federation_urls import local_object_for_url
from app.models import Community, Post, PostReply, Relay, utcnow
from app.relays import RELAY_ACCEPTED, RELAY_PENDING, RELAY_REFUSED, relay_context
from app.relays import subscribe as relay_subscribe
from app.storefront import acting_as_primary, is_hosted_uri
from app.utils import get_task_session, instance_banned, patch_db_session


def _verified(request, relay) -> bool:
    """Whether the request verifies under the relay's stored key, with nothing fetched."""
    try:
        HttpSignature.verify_request(request, relay.public_key, POST_REQUIRED)
        return True
    except (VerificationError, ValueError, TypeError, UnsupportedAlgorithm):
        # the stored key is not a loadable PEM, which counts as not verified
        return False


def _key_owner(request) -> str:
    """The actor a request's signature keyId belongs to (the keyId without its fragment)."""
    return (request_key_id(request) or '').split('#')[0]


def _relay_key(relay):
    """The relay's current public key from its actor document, None when it cannot be read."""
    try:
        return relay_subscribe.detect_relay(relay.url)['public_key']
    except relay_subscribe.RelayError:
        return None


def _store_relay_key(relay, pem):
    """Keep the relay's key after a refetch."""
    relay.public_key = pem
    db.session.commit()


def _verified_with_refetch(request, relay) -> bool:
    """As _verified, but a failure may refetch the relay's key: at most once per relay in KEY_REFETCH_SECONDS, and only
    for a keyId on the relay actor's own host (signature.verify_refreshing_key)."""
    try:
        verify_refreshing_key(request, relay.public_key, POST_REQUIRED, owner_url=relay.actor_id,
                              rate_key=f'relay-refetch:{relay.id}', fetch_key=lambda: _relay_key(relay),
                              store_key=lambda pem: _store_relay_key(relay, pem))
        return True
    except VerificationError:
        return False


def relay_for_forwarded(request):
    """The accepted relay that HTTP-signed this request on behalf of the activity's author (Mastodon style)."""
    owner = _key_owner(request)
    if not owner:
        return None
    relay = db.session.query(Relay).filter(Relay.actor_id == owner, Relay.state == RELAY_ACCEPTED,
                                           Relay.public_key.isnot(None)).first()
    if relay is None or not _verified(request, relay):
        return None
    return relay


def _answered_follow_id(activity):
    """The id of the Follow an Accept or Reject answers, embedded or named."""
    obj = activity.get('object')
    if isinstance(obj, dict):
        return obj.get('id')
    return obj if isinstance(obj, str) else None


def _answer_follow(relay, request_json, activity_type, saved_json):
    """Record the relay's answer when it is for our pending Follow; log either way."""
    activity_id = request_json.get('id') or ''
    follow_id = _answered_follow_id(request_json)
    if relay.state != RELAY_PENDING:
        log_incoming_ap(activity_id, APLOG_FOLLOW, APLOG_IGNORED, saved_json, 'Relay is not awaiting an answer')
    elif follow_id is not None and follow_id != relay.follow_activity_id:
        log_incoming_ap(activity_id, APLOG_FOLLOW, APLOG_IGNORED, saved_json, 'Relay answered a different Follow')
    else:
        relay.state = RELAY_ACCEPTED if activity_type == 'Accept' else RELAY_REFUSED
        relay.answered_at = utcnow()
        db.session.commit()
        log_incoming_ap(activity_id, APLOG_FOLLOW, APLOG_SUCCESS, saved_json)


def _follows_the_instance_actor(request_json) -> bool:
    """Whether a Follow's object is this server's instance actor."""
    obj = request_json.get('object')
    return (obj.get('id') if isinstance(obj, dict) else obj) == instance_actor_url()


def _accept_follow_back(relay, request_json):
    """barkshark ActivityRelay follows a non-Mastodon instance back only after accepting its Follow, so the
    follow-back settles a pending row whose Accept never arrived. It is always answered."""
    follow = {key: request_json[key] for key in ('id', 'type', 'actor', 'object') if key in request_json}
    if current_app.debug:
        send_relay_follow_accept(relay.id, follow)
    else:
        send_relay_follow_accept.apply_async(args=(relay.id, follow), queue='background')
    if relay.state == RELAY_PENDING:
        relay.state = RELAY_ACCEPTED
        relay.answered_at = utcnow()
        db.session.commit()
    log_incoming_ap(request_json.get('id') or '', APLOG_FOLLOW, APLOG_SUCCESS, None)


def relay_actor_gate(request, request_json):
    """A response tuple for a relay's Accept/Reject, its Follow of the instance actor, or an Announce from an
    accepted relay; else None.

    Runs after HttpSignature.precheck, so the Digest and date have already been checked."""
    actor = request_json.get('actor')
    if not isinstance(actor, str):
        return None
    activity_type = request_json.get('type')
    if activity_type not in ('Accept', 'Reject', 'Announce', 'Follow'):
        return None
    if activity_type == 'Follow' and not _follows_the_instance_actor(request_json):
        return None
    relay = db.session.query(Relay).filter(Relay.actor_id == actor).first()
    if relay is None or (activity_type == 'Announce' and relay.state != RELAY_ACCEPTED):
        return None   # not a relay, or not subscribed (yet): ordinary traffic, the follow gate applies
    if not _verified_with_refetch(request, relay):
        log_incoming_ap(request_json.get('id') or '', APLOG_NOTYPE, APLOG_FAILURE, None,
                        'Relay signature did not verify')
        return '', 401
    if not claim_activity(request_json.get('id') or '', actor):   # only once verified may the id be remembered
        log_incoming_ap(request_json.get('id') or '', APLOG_DUPLICATE, APLOG_IGNORED, None,
                        'Already aware of this activity')
        return '', 200
    try:
        if activity_type == 'Announce':
            obj = request_json.get('object')
            uri = obj.get('id') if isinstance(obj, dict) else obj
            if isinstance(uri, str):
                if current_app.debug:
                    process_relayed_announce(relay.id, uri)
                else:
                    process_relayed_announce.apply_async(args=(relay.id, uri), queue='background')
        elif activity_type == 'Follow':
            _accept_follow_back(relay, request_json)
        else:
            _answer_follow(relay, request_json, activity_type, None)
    except Exception:
        release_activity(request_json.get('id') or '', actor)   # the relay's retry must be processed
        raise
    return '', 200


def accept_unsigned_forward(relay, request_json, saved_json, activity_type):
    """A forward that accepted `relay` HTTP-signed but whose body has no verifiable LD signature. The relay's copy is
    never used: a Create's object is fetched from its origin in the background, where process_relayed_announce
    re-checks the relay rules. Always answered 200, so the relay keeps delivering. `activity_type` is the normalised
    type string (an array-valued JSON-LD `type` reduced to one)."""
    activity_id = request_json.get('id') or ''
    actor = request_json.get('actor')
    if activity_type != 'Create':
        log_incoming_ap(activity_id, APLOG_NOTYPE, APLOG_IGNORED, saved_json,
                        f'relayed {activity_type} without a verifiable signature')
        return '', 200
    obj = request_json.get('object')
    uri = obj.get('id') if isinstance(obj, dict) else obj
    if not isinstance(uri, str) or not uri:
        log_incoming_ap(activity_id, APLOG_CREATE, APLOG_IGNORED, saved_json, 'relayed object has no id')
        return '', 200
    if isinstance(obj, dict):   # the unverified copy can only make us skip a fetch, never accept content
        allowed, reason = relayed_activity_allowed(request_json)
        if not allowed:
            log_incoming_ap(activity_id, APLOG_CREATE, APLOG_IGNORED, saved_json, reason)
            return '', 200
    host = host_of(uri)
    if not host or not isinstance(actor, str) or host != host_of(actor):
        log_incoming_ap(activity_id, APLOG_CREATE, APLOG_IGNORED, saved_json, 'relayed object host does not match actor')
        return '', 200
    if instance_banned(host):
        log_incoming_ap(activity_id, APLOG_CREATE, APLOG_IGNORED, saved_json, 'relayed object from a banned instance')
        return '', 200
    # Claimed in the relay's namespace, last: the relay's unverified copy must not claim the author's activity id
    if not claim_activity(activity_id, relay.actor_id):
        log_incoming_ap(activity_id, APLOG_DUPLICATE, APLOG_IGNORED, saved_json, 'Already aware of this activity')
        return '', 200
    try:
        if current_app.debug:
            process_relayed_announce(relay.id, uri)
        else:
            process_relayed_announce.apply_async(args=(relay.id, uri), queue='background')
    except Exception:
        release_activity(activity_id, relay.actor_id)   # the relay's retry must be processed
        raise
    log_incoming_ap(activity_id, APLOG_CREATE, APLOG_SUCCESS, saved_json,
                    'relayed object queued for fetch from its origin')
    return '', 200


def _exists(ap_id) -> bool:
    """Whether a post or comment with this id is stored here."""
    return isinstance(ap_id, str) and bool(Post.get_by_ap_id(ap_id) or PostReply.get_by_ap_id(ap_id))


def _target_community(post_data):
    """The known community a relayed object is addressed to, else None."""
    audience = post_data.get('audience')
    if isinstance(audience, str) and audience:
        return db.session.query(Community).filter(func.lower(Community.ap_profile_id) == audience.lower(),
                                                   Community.ap_deleted_at.is_(None)).first()
    return None


def _reply_parent(post_data):
    """The stored Post or PostReply a relayed reply answers, else None."""
    target = post_data.get('inReplyTo')
    if not target:
        return None
    return Post.get_by_ap_id(target) or PostReply.get_by_ap_id(target)


def _reply_target_open(parent) -> bool:
    """False for a parent the normal reply path would not let anyone reply under.

    The reply path itself refuses a locked or archived post, a locked reply, a local-only community and a
    banned author; a deleted parent and a private community it does not."""
    post = parent if isinstance(parent, Post) else parent.post
    if parent.deleted or post.deleted:
        return False
    community = post.community
    return not (community.private or community.local_only or community.banned)


def relayed_object_allowed(obj):
    """(allowed, reason) for a relayed object: a reply only under an open thread held here, a community's post only when
    the community is known here, any other post always."""
    if not isinstance(obj, dict):
        return False, 'relayed object is not an object'
    reply_to = obj.get('inReplyTo')
    if reply_to:
        target = reply_to.get('id') if isinstance(reply_to, dict) else reply_to
        parent = (Post.get_by_ap_id(target) or PostReply.get_by_ap_id(target)) if isinstance(target, str) else None
        if parent is None:
            return False, 'relayed reply to a post this instance does not have'
        if not _reply_target_open(parent):
            return False, 'relayed reply to a closed thread'
        return True, ''
    if obj.get('audience') and _target_community(obj) is None:
        return False, 'relayed post for a community this instance does not have'
    return True, ''


def relayed_activity_allowed(activity):
    """(allowed, reason) for a relayed activity: never a boost, an Update only of something held here, a Create by its
    object (relayed_object_allowed)."""
    activity_type = activity.get('type')
    if activity_type == 'Announce':
        return False, 'relayed boost'
    if activity_type == 'Create':
        return relayed_object_allowed(activity.get('object'))
    if activity_type == 'Update':   # an Update of an object we lack would be created as new content
        obj = activity.get('object')
        uri = obj.get('id') if isinstance(obj, dict) else obj
        if not isinstance(uri, str) or not _exists(uri):
            return False, 'relayed update of an object this instance does not have'
    return True, ''


@celery.task
@acting_as_primary()   # instance-level: the primary domain's, whoever queued it
def send_relay_follow_accept(relay_id, follow):
    """Accept a relay's Follow of the instance actor, in a worker."""
    session = get_task_session()
    try:
        with patch_db_session(session):
            relay = session.get(Relay, relay_id)
            if relay is not None:
                relay_subscribe.send_follow_accept(relay, follow)
    finally:
        session.close()


@celery.task
@acting_as_primary()   # instance-level: the primary domain's, whoever queued it
def process_relayed_announce(relay_id, object_uri):
    """Fetch a relayed object from its origin and store it (an Announce-style relay's Announce, or a Mastodon-style
    forward with no verifiable LD signature)."""
    session = get_task_session()
    try:
        with patch_db_session(session):
            if _exists(object_uri):   # an item already stored is never modified by a relay
                return
            if is_hosted_uri(object_uri):   # in the database or nowhere, never fetched from ourselves
                if local_object_for_url(object_uri) is None:
                    log_incoming_ap(object_uri, APLOG_ANNOUNCE, APLOG_IGNORED, None,
                                    'relayed object on a domain of ours, not here')
                return
            post_data = remote_object_to_json(object_uri, retry_delay=0)
            if not post_data:
                log_incoming_ap(object_uri, APLOG_ANNOUNCE, APLOG_FAILURE, None, 'Could not fetch relayed object')
                return
            allowed, reason = relayed_object_allowed(post_data)
            if not allowed:
                log_incoming_ap(object_uri, APLOG_ANNOUNCE, APLOG_IGNORED, None, reason)
                return
            if isinstance(post_data.get('inReplyTo'), dict):   # the reply code reads a parent's URL, not an object
                post_data['inReplyTo'] = post_data['inReplyTo']['id']
            parent = _reply_parent(post_data)
            community = (parent.community if parent is not None else
                         _target_community(post_data) or find_microblogging_community())
            if _exists(post_data.get('id')):   # a relay may announce a URL that differs from the canonical id
                return
            with relay_context(relay_id):
                # No announce id: it would become post.ap_announce_id and be re-emitted in outboxes
                created = create_resolved_object(object_uri, post_data, host_of(object_uri), community, None, False)
            if created is None:
                log_incoming_ap(object_uri, APLOG_ANNOUNCE, APLOG_IGNORED, None, 'relayed object was refused')
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
