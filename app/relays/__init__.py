"""ActivityPub relay support (docs/superpowers/specs/2026-10-08-activitypub-relays-design.md): the states and styles of
a relay, and the context marking what one delivered. Imports nothing from app.models, so models.py can import the
context at the top."""
from contextlib import contextmanager
from contextvars import ContextVar

RELAY_PENDING = 'pending'
RELAY_ACCEPTED = 'accepted'
RELAY_REFUSED = 'refused'
RELAY_FAILED = 'failed'
STYLE_MASTODON = 'mastodon'
STYLE_LITEPUB = 'litepub'
PUBLIC = 'https://www.w3.org/ns/activitystreams#Public'
FOLLOW_PATH = '/activities/relay-follow/'

current_relay_id: ContextVar = ContextVar('current_relay_id', default=None)


@contextmanager
def relay_context(relay_id):
    """Marks what is ingested inside the block as delivered by this relay: new_post records it as post.relay_id, and it
    is never re-broadcast."""
    token = current_relay_id.set(relay_id)
    try:
        yield
    finally:
        current_relay_id.reset(token)
