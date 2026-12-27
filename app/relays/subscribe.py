"""Subscribing the instance actor to relays: finding out what kind a relay is, following it, and undoing that."""
import uuid
from urllib.parse import urlsplit, urlunsplit

from flask import current_app

from app.extensions import db
from app.activitypub.signature import send_post_request
from app.activitypub.fetch import remote_object_to_json
from app.discovery.instance_answers import instance_actor_url
from app.federation_urls import instance_actor_signing
from app.models import Relay, utcnow
from app.relays import FOLLOW_PATH, PUBLIC, RELAY_ACCEPTED, RELAY_PENDING, STYLE_LITEPUB, STYLE_MASTODON
from app.storefront import acting_as_primary, primary_domain


class RelayError(Exception):
    """A relay that cannot be added or retried, with a reason fit to show the admin."""


def _signing():
    """The primary domain's instance actor key (Site row 1's) and keyId, which sign everything sent to a relay. Raises
    MissingInstanceKey when it has none."""
    return instance_actor_signing(primary_domain())


def _actor_parts(document):
    """(id, inbox, public key PEM) of an actor document, None when it is not one; the inbox and key may be None."""
    if not isinstance(document, dict) or not isinstance(document.get('id'), str):
        return None
    key = document.get('publicKey')
    pem = key.get('publicKeyPem') if isinstance(key, dict) else None
    return document['id'], document.get('inbox'), pem


RELAY_ACTOR_TYPES = ('Application', 'Service')


RELAY_ACTOR_TYPES = ('Application', 'Service')


@acting_as_primary()   # a relay is the primary domain's, whichever admin added it
def detect_relay(url: str) -> dict:
    """The relay at `url`: its style, inbox, actor and key. Reached from the admin relay page and the relay CLI
    (add_relay, retry_relay) and from inbox signature verification (inbound._relay_key); no housekeeping task calls
    it, so no fetch here sleeps or retries."""
    parts = urlsplit(url)
    if parts.path.rstrip('/').endswith('/inbox'):
        actor_url = urlunsplit(parts._replace(path=parts.path.rstrip('/')[:-len('inbox')] + 'actor'))
        document = remote_object_to_json(actor_url, retry_delay=0)
        is_relay = isinstance(document, dict) and document.get('type') in RELAY_ACTOR_TYPES
        found = _actor_parts(document) if is_relay else None
        actor_id, public_key = (found[0], found[2]) if found else (None, None)
        return {'style': STYLE_MASTODON, 'inbox_url': url, 'actor_id': actor_id, 'public_key': public_key}
    document = remote_object_to_json(url, retry_delay=0)
    found = _actor_parts(document)
    if not found or not isinstance(found[1], str):
        raise RelayError(f'{url} is not a relay actor with an inbox')
    if document.get('type') not in RELAY_ACTOR_TYPES:
        raise RelayError(f'{url} is not a relay actor')
    return {'style': STYLE_LITEPUB, 'inbox_url': found[1], 'actor_id': found[0], 'public_key': found[2]}


def relay_follow_activity(relay) -> dict:
    """The Follow for this relay's style; an Undo embeds the same one."""
    follow = {'type': 'Follow', 'id': relay.follow_activity_id, 'actor': instance_actor_url()}
    if relay.style == STYLE_MASTODON:
        # Addressed to nobody, as Mastodon's own relay Follow is: Activity-Relay treats anything addressed to Public as
        # an activity to relay, and answers a Follow so addressed with a 202 and nothing else
        return {**follow, 'object': PUBLIC}
    return {**follow, 'object': relay.actor_id, 'to': [relay.actor_id]}


def _new_follow_id() -> str:
    """A new Follow id under this server's own path, unique as a relay may drop an id it has seen."""
    return f"{current_app.config['SERVER_URL']}{FOLLOW_PATH}{uuid.uuid4()}"


def send_relay_follow(relay) -> None:
    """Deliver the relay's current Follow, signed as the instance actor."""
    private_key, key_id = _signing()
    send_post_request(relay.inbox_url, relay_follow_activity(relay), private_key, key_id, timeout=10)


def send_follow_accept(relay, follow: dict) -> None:
    """Accept the relay's Follow of the instance actor."""
    accept = {'type': 'Accept', 'id': f"{current_app.config['SERVER_URL']}/activities/accept/{uuid.uuid4()}",
              'actor': instance_actor_url(), 'object': follow, 'to': [relay.actor_id]}
    private_key, key_id = _signing()
    send_post_request(relay.inbox_url, accept, private_key, key_id, timeout=10)


def add_relay(url: str) -> Relay:
    """Subscribe to the relay at `url`: stored as pending until its Accept arrives. RelayError when it is known already
    or is no relay."""
    url = url.strip()
    if db.session.query(Relay).filter_by(url=url).first():
        raise RelayError(f'{url} is already a relay')
    found = detect_relay(url)
    relay = Relay(url=url, follow_activity_id=_new_follow_id(), state=RELAY_PENDING, created_at=utcnow(), **found)
    db.session.add(relay)
    db.session.commit()
    send_relay_follow(relay)
    return relay


def _collection_items(collection) -> list:
    """The ids a collection or collection page lists, [] when it lists none."""
    if not isinstance(collection, dict):
        return []
    items = collection.get('items', collection.get('orderedItems'))
    if not isinstance(items, list):
        return []
    return [item.get('id') if isinstance(item, dict) else item for item in items]


@acting_as_primary()
def _lists_us_as_follower(relay) -> bool:
    """True when the relay's followers collection names the instance actor: barkshark ActivityRelay lists every instance
    it accepted there, and its Accept does not always arrive. Only the collection and its first page are read, on the
    relay actor's own host. No fetch sleeps or retries.
    """
    if not relay.actor_id:
        return False
    actor = remote_object_to_json(relay.actor_id, retry_delay=0)
    followers = actor.get('followers') if isinstance(actor, dict) else None
    if not isinstance(followers, str) or urlsplit(followers).hostname != urlsplit(relay.actor_id).hostname:
        return False
    collection = remote_object_to_json(followers, retry_delay=0)
    first = collection.get('first') if isinstance(collection, dict) else None
    if isinstance(first, str) and urlsplit(first).hostname == urlsplit(relay.actor_id).hostname:
        first = remote_object_to_json(first, retry_delay=0)
    me = instance_actor_url()
    return me in _collection_items(collection) or me in _collection_items(first)


def retry_relay(relay) -> None:
    """Read the relay's actor again and send a new Follow, or mark it accepted when it already lists this server."""
    for name, value in detect_relay(relay.url).items():
        if value is not None:   # a failed fetch must not erase an actor or key we already know
            setattr(relay, name, value)
    if _lists_us_as_follower(relay):   # already accepted, its Accept lost: following again would not help
        relay.state = RELAY_ACCEPTED
        relay.answered_at = utcnow()
        relay.last_error = None
        db.session.commit()
        return
    relay.follow_activity_id = _new_follow_id()
    relay.state = RELAY_PENDING
    relay.answered_at = None
    relay.last_error = None
    db.session.commit()
    send_relay_follow(relay)


def refresh_relays() -> list:
    """Send each accepted relay a Follow under a new id; returns (relay, error) for each that could not be sent.

    Run after this instance restarts: AodeRelay stops all requests to a host for a day after ten failed deliveries,
    unless it gets a signed request from it. The state stays accepted, as a pending row would let the relay's
    Announces through the ordinary follow gate (inbound.relay_actor_gate). A relay that remembers activity ids would
    drop a repeated one.
    """
    failed = []
    for relay in db.session.query(Relay).filter_by(state=RELAY_ACCEPTED).order_by(Relay.id).all():
        relay.follow_activity_id = _new_follow_id()
        db.session.commit()
        try:
            send_relay_follow(relay)
        except Exception as error:   # one relay that cannot be sent to must not stop the others
            failed.append((relay, error))
    return failed


def remove_relay(relay) -> None:
    """Unfollow the relay and forget it. The row goes even when the Undo cannot be sent."""
    try:
        undo = {'type': 'Undo', 'actor': instance_actor_url(), 'object': relay_follow_activity(relay),
                'id': f"{current_app.config['SERVER_URL']}/activities/undo/{uuid.uuid4()}"}
        private_key, key_id = _signing()
        send_post_request(relay.inbox_url, undo, private_key, key_id, timeout=10)
    except Exception as error:
        current_app.logger.info(f'relays: undo to {relay.inbox_url} failed: {type(error).__name__}')
    db.session.delete(relay)
    db.session.commit()
