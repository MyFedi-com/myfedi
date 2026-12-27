"""What the inbox needs to read an Accept or Reject of the instance actor's Follow, and what delivery needs to record
that such a Follow was refused. It imports nothing from app.activitypub, so routes.py can import it at the top without a
cycle through instance_actor -> signature."""
from urllib.parse import urlsplit

from flask import current_app

from app.extensions import db
from app.discovery import SYNC_ACCEPTED, SYNC_FAILED
from app.tables.discovery import DiscoveryPersonSync, DiscoverySync

# Final refusals. The send queue retries a 5xx or 429, and a transport failure may pass.
DEFINITIVE_REFUSALS = (401, 403, 404, 406, 410)


def instance_actor_url() -> str:
    """The actor id proactive Follows are sent from."""
    return f"{current_app.config['SERVER_URL']}/actor"


def _host(url: str) -> str:
    """A URL's host in lower case, or '' (which matches no host) when it cannot be parsed."""
    try:
        return (urlsplit(url).hostname or '').lower()
    except ValueError:
        return ''


SYNC_TABLES = (DiscoverySync, DiscoveryPersonSync)


def _by_uuid(session, follow_uuid: str):
    """The channel's or person's sync row that sent the Follow with this uuid, or None."""
    for table in SYNC_TABLES:
        row = session.query(table).filter_by(follow_uuid=follow_uuid).first()
        if row is not None:
            return row
    return None


def _by_target(target: str):
    """The sync row that follows this actor, whatever the case of its URL, or None."""
    for table in SYNC_TABLES:
        row = db.session.query(table).filter(db.func.lower(table.follow_target) == target.lower()).first()
        if row is not None:
            return row
    return None


def _row_for(follow, signer: str):
    """The row a Follow (a dict, or its id as a string) names, when `signer` is on the followed actor's host."""
    row = None
    follow_id = follow.get('id') if isinstance(follow, dict) else follow
    if isinstance(follow_id, str) and '/activities/follow/' in follow_id:
        row = _by_uuid(db.session, follow_id.rsplit('/', 1)[-1])
    elif isinstance(follow, dict) and isinstance(follow.get('object'), str):
        row = _by_target(follow['object'])
    if row is None or _host(row.follow_target) != _host(signer):
        return None
    return row


def instance_actor_answer(activity: dict, signer: str):
    """(ours, row) for an Accept/Reject. `ours` is True when the answered Follow came from the instance actor: a
    Follow object whose actor is /actor, or a bare follow id that a sync row holds. `row` is that row, only when the
    signed `signer` is on the followed actor's host (anyone can name a uuid)."""
    obj = activity.get('object')
    if isinstance(obj, dict):
        if obj.get('actor') != instance_actor_url():
            return False, None
        return True, _row_for(obj, signer)
    if isinstance(obj, str):
        held = _by_uuid(db.session, obj.rsplit('/', 1)[-1])
        if held is None:
            return False, None
        return True, _row_for(obj, signer)
    return False, None


def record_answer(row, state: str) -> None:
    """Store the peer's answer (SYNC_ACCEPTED or SYNC_REJECTED) on the sync row."""
    row.follow_state = state
    db.session.commit()


def record_delivery_refusal(session, body, status_code) -> None:
    """When a peer refuses the instance actor's Follow outright, mark its sync row failed, so the status table says
    so instead of "Waiting for an answer" for a week. An Accept that already arrived stands."""
    if status_code not in DEFINITIVE_REFUSALS or not isinstance(body, dict):
        return
    if body.get('type') != 'Follow' or body.get('actor') != instance_actor_url():
        return
    follow_id = body.get('id')
    if not isinstance(follow_id, str) or '/activities/follow/' not in follow_id:
        return
    row = _by_uuid(session, follow_id.rsplit('/', 1)[-1])
    if row is None or row.follow_state == SYNC_ACCEPTED:
        return
    row.follow_state = SYNC_FAILED
    row.last_error = f'Follow refused: HTTP {status_code}'
    session.commit()
