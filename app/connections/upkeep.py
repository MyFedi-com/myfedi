"""The daily check of connections whose service limits how long a member's data is kept once their access ends (spec
2026-11-13-connected-accounts-design.md §20): `Service.forget_after`, YouTube's alone.

A connection that works has its name read again, so what is stored is never older than a day, and a removal made at
the service is noticed without waiting for a post. One that has needed reconnecting for `forget_after` is deleted."""
from flask import current_app
from flask_babel import _

from app.extensions import celery, db
from app.clock import utcnow
from app.connections import SERVICES, AuthFailed, Service, ServiceError, sealing_available
from app.connections.apps import current, for_domain
from app.connections.dispatch import disconnect
from app.connections.tokens import REAUTH, needs_reconnecting, usable_tokens
from app.constants import NOTIF_DEFAULT
from app.models import Notification
from app.tables.connections import SocialConnection
from app.utils import get_task_session, patch_db_session


def check(connection: SocialConnection, service: Service) -> None:
    """Read the account's name with the connection's tokens, or mark it as needing reconnecting. Any other failure
    is left to tomorrow's check."""
    connection_id = connection.id
    with for_domain(connection.user.site_domain_id):
        app = current(service.kind_of(connection.variant))
        try:
            if app is None or (connection.app_client_id and connection.app_client_id != app.client_id):   # C11
                raise AuthFailed(_('This account was connected through an app this site no longer uses: connect it '
                                   'again.'))
            name = service.account_name(usable_tokens(connection_id, service))
            connection = db.session.get(SocialConnection, connection_id)
            connection.remote_name = name[:255]
        except AuthFailed as failure:
            needs_reconnecting(db.session.get(SocialConnection, connection_id), service, failure.message)
        except ServiceError as failure:
            current_app.logger.info(f'connections: check of connection {connection_id}: {failure.message}')
    db.session.commit()


def forget(connection_id: int, service: Service) -> bool:
    """Delete a connection that has needed reconnecting for too long, and tell its member; whether it was. Read again
    under its lock: the member may have just reconnected it."""
    connection = db.session.query(SocialConnection).filter(
        SocialConnection.id == connection_id, SocialConnection.state == REAUTH,
        SocialConnection.reauth_at <= utcnow() - service.forget_after).with_for_update().populate_existing().first()
    if connection is None:
        db.session.commit()
        return False
    db.session.add(Notification(
        title=_('Your %(service)s account %(name)s was disconnected: our access to it had ended',
                service=service.label, name=connection.remote_name)[:150],
        url='/user/settings/connections', user_id=connection.user_id, author_id=connection.user_id,
        notif_type=NOTIF_DEFAULT, subtype='connection_forgotten', targets={}))
    disconnect(connection)
    return True


def daily() -> None:
    """Every such connection, each on its own: one that fails unexpectedly is logged and the rest go on. Deleting
    needs no key and no switch; checking needs the key."""
    for service in [service for service in SERVICES.values() if service.forget_after is not None]:
        rows = db.session.query(SocialConnection.id, SocialConnection.state).filter_by(service=service.name).all()
        for connection_id, state in rows:
            try:
                if state == REAUTH:
                    forget(connection_id, service)
                elif sealing_available() and (connection := db.session.get(SocialConnection, connection_id)):
                    check(connection, service)
            except Exception:
                db.session.rollback()
                current_app.logger.exception(f'connections: daily check of connection {connection_id} failed')


@celery.task
def daily_task() -> None:
    session = get_task_session()
    try:
        with patch_db_session(session):
            daily()
    finally:
        session.close()
