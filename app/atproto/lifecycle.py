"""Accounts coming and going: Jetstream's `identity` and `account` events.

For an ATProto account someone here follows:

    identity    its handle and profile are read again
    account     inactive: its posts and replies are hidden until it is active again;
                deleted: its content is purged and the account deleted, as a remote user's Delete does

For a member's own Bluesky account (a connection's DID):

    identity    its handle is updated; a hosted account whose DID document names another server is `moved`,
                and the member is told
    account     suspended or taken down: a hosted account is `suspended`, an OAuth one waits to be reconnected,
                and the member is told; active again: restored; deleted: the connection goes, unless PieFed is
                deleting that hosted account already
"""
from flask_babel import _

from app.extensions import db
from app.atproto import actors
from app.atproto import identity as atproto_identity
from app.atproto.resolve import did_document, pds_of
from app.connections import bluesky_hosted as hosted
from app.connections.tokens import REAUTH
from app.constants import NOTIF_DEFAULT
from app.models import Notification
from app.tables.connections import SocialConnection
from app.user.utils import purge_remote_user_then_delete

INACTIVE_STATES = ('takendown', 'suspended')   # Bluesky's moderation; a deactivation is the member's own
STATUS_NOTE = 'Bluesky: account '                 # marks a last_error that says Bluesky itself stopped the account


def tell(connection: SocialConnection, title: str) -> None:
    """A notification to the connection's member, linking to their connections. The caller commits."""
    db.session.add(Notification(title=title[:150], url='/user/settings/connections', user_id=connection.user_id,
                                author_id=connection.user_id, notif_type=NOTIF_DEFAULT, subtype='bluesky_account',
                                targets={'connection_id': connection.id}))


def ours(did: str) -> list:
    """The members' connections whose Bluesky account this is."""
    return SocialConnection.query.filter_by(service='bluesky', remote_id=did).order_by(SocialConnection.id).all()


def identity(did: str) -> None:
    """An identity event: the DID's handle or server may have changed."""
    connections = ours(did)
    if connections:
        own_identity(did, connections)
        return
    user = actors.actor_for(did, fetch_new=False)
    if user is not None:
        actors.refresh(user)


def own_identity(did: str, connections: list) -> None:
    """A member's own account's identity event: its new handle, and a hosted account that left our PDS marked moved.
    Commits."""
    document = did_document(did)
    handle = actors.verified_handle(did, document)
    server = pds_of(document)
    for connection in connections:
        if handle != did:
            connection.remote_name = handle[:255]
        if connection.variant == hosted.HOSTED and connection.slot_state not in (hosted.MOVED, hosted.DELETING) and \
                server != hosted.pds_url().rstrip('/'):
            connection.slot_state = hosted.MOVED
            tell(connection, _('Your Bluesky account @%(handle)s moved to another server. Connect it again to keep '
                               'using it here.', handle=connection.remote_name))
    db.session.commit()


def account(did: str, active, status) -> None:
    """An account event: `active` true or false, and, when false, `status` (deactivated, suspended, takendown,
    deleted...)."""
    if not isinstance(active, bool):
        return
    connections = ours(did)
    if connections:
        for connection in connections:
            own_account(connection, active, status)
        db.session.commit()
        return
    user = actors.actor_for(did, fetch_new=False)
    if user is None or user.deleted:
        return
    if active:
        actors.restore_content(user)
    elif status == 'deleted':
        purge_remote_user_then_delete(user.id)
    else:
        actors.hide_content(user)


def own_account(connection: SocialConnection, active: bool, status) -> None:
    """A member's own account's event. The caller commits."""
    is_hosted = connection.variant == hosted.HOSTED
    if active:
        if is_hosted and connection.slot_state == hosted.SUSPENDED:
            connection.slot_state = hosted.ACTIVE
            tell(connection, _('Your Bluesky account @%(handle)s is back.', handle=connection.remote_name))
            db.session.commit()
            atproto_identity.caught_up(connection.user_id)
        elif not is_hosted and connection.state == REAUTH and (connection.last_error or '').startswith(STATUS_NOTE):
            connection.state, connection.last_error = 'ok', None
            tell(connection, _('Your Bluesky account @%(handle)s is back.', handle=connection.remote_name))
            db.session.commit()
            atproto_identity.caught_up(connection.user_id)
        return
    if status == 'deleted':
        if not (is_hosted and connection.slot_state == hosted.DELETING):
            tell(connection, _('Your Bluesky account @%(handle)s was deleted on Bluesky.',
                               handle=connection.remote_name))
            db.session.delete(connection)
        return
    if status not in INACTIVE_STATES:   # deactivated: by PieFed itself for a hosted one, or by the member
        return
    if is_hosted and connection.slot_state == hosted.ACTIVE:
        connection.slot_state = hosted.SUSPENDED
    elif not is_hosted:
        connection.state, connection.last_error = REAUTH, f'{STATUS_NOTE}{status}'
    else:
        return
    tell(connection, _('Bluesky suspended your account @%(handle)s: nothing goes to it until Bluesky restores it.',
                       handle=connection.remote_name))
