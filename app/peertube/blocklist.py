"""A person's blocks from PeerTube's app: their account and server blocks, through the shared functions the web and the
Mastodon API call, and the status of accounts and hosts. `blockedByServer` says, for a host, whether this site has
banned it, which the web's instances page shows anyone; for an account it is false, as a banned account is not found
here."""
from flask import g, jsonify, request
from sqlalchemy import desc

from app.extensions import db
from app.constants import SRC_API
from app.local_only import without_hidden_here
from app.models import BannedInstances, Instance, InstanceBlock, User, UserBlock
from app.peertube import bp, entities
from app.peertube.actors import find_person
from app.peertube.auth import failure, signed_in
from app.peertube.entities import not_found, problem
from app.shared.site import block_remote_instance, unblock_remote_instance
from app.shared.user import block_another_user, unblock_another_user
from app.storefront import hidden_instance_ids, instance_visible_here, normalise_host
from app.utils import Authorised

MAX_ASKED = 50   # names in one status request


def _fields() -> dict:
    """The request's JSON object, or its form when it sent none."""
    fields = request.get_json(silent=True)
    return fields if isinstance(fields, dict) else request.form.to_dict()


def _blocked_account(row) -> dict:
    """A (User, when) row as PeerTube's AccountBlock."""
    person, when = row
    return {'byAccount': entities.account(g.oauth_user), 'blockedAccount': entities.account(person),
            'createdAt': entities.timestamp(when or entities.EPOCH)}


@bp.route('/api/v1/users/me/blocklist/accounts')
@signed_in()
def blocked_accounts():
    """The accounts the person blocks, newest first."""
    query = db.session.query(User, UserBlock.created_at).join(UserBlock, UserBlock.blocked_id == User.id).filter(
        UserBlock.blocker_id == g.oauth_user.id, User.deleted == False)
    query = without_hidden_here(query, User, True)
    return entities.paged(query.order_by(desc(UserBlock.created_at), desc(UserBlock.id)), _blocked_account)


@bp.route('/api/v1/users/me/blocklist/accounts', methods=['POST'])
@signed_in('write')
def block_account():
    """Block an account the person can see, through the shared block."""
    handle = _fields().get('accountName')
    person = find_person(handle) if isinstance(handle, str) else None
    if person is None:
        return not_found()
    try:
        block_another_user(person.id, SRC_API, Authorised(g.oauth_user))
    except Exception as error:
        return failure(error)
    return '', 204


@bp.route('/api/v1/users/me/blocklist/accounts/<person>', methods=['DELETE'])
@signed_in('write')
def unblock_account(person):
    """Take back a block; 404 when there is none."""
    found = find_person(person)
    if found is None or UserBlock.query.filter_by(blocker_id=g.oauth_user.id, blocked_id=found.id).first() is None:
        return not_found()
    unblock_another_user(found.id, SRC_API, Authorised(g.oauth_user))
    return '', 204


def _blocked_server(row) -> dict:
    """An (Instance, when) row as PeerTube's ServerBlock."""
    server, when = row
    return {'byAccount': entities.account(g.oauth_user), 'blockedServer': {'host': server.domain},
            'createdAt': entities.timestamp(when or entities.EPOCH)}


@bp.route('/api/v1/users/me/blocklist/servers')
@signed_in()
def blocked_servers():
    """The servers the person blocks, newest first."""
    query = db.session.query(Instance, InstanceBlock.created_at).join(
        InstanceBlock, InstanceBlock.instance_id == Instance.id).filter(InstanceBlock.user_id == g.oauth_user.id,
                                                                        Instance.id.not_in(hidden_instance_ids()))
    return entities.paged(query.order_by(desc(InstanceBlock.created_at), desc(InstanceBlock.instance_id)),
                          _blocked_server)


def _server(host) -> Instance | None:
    """A server this site knows and shows here, by its host as any client spells it."""
    domain = normalise_host(host.strip()) if isinstance(host, str) and host.strip() else ''
    server = Instance.query.filter(Instance.domain == domain).first() if domain else None
    return server if server is not None and instance_visible_here(server.id) else None


@bp.route('/api/v1/users/me/blocklist/servers', methods=['POST'])
@signed_in('write')
def block_server():
    """Block a server known here; the shared block refuses one's own."""
    server = _server(_fields().get('host'))
    if server is None:
        return problem(400, 'invalid_request', 'No server of that host is known here')
    try:
        block_remote_instance(server.id, SRC_API, Authorised(g.oauth_user))
    except Exception as error:
        return failure(error)
    return '', 204


@bp.route('/api/v1/users/me/blocklist/servers/<domain>', methods=['DELETE'])
@signed_in('write')
def unblock_server(domain):
    """Take back a server block; 404 when there is none."""
    server = _server(domain)
    if server is None or InstanceBlock.query.filter_by(user_id=g.oauth_user.id, instance_id=server.id).first() is None:
        return not_found()
    unblock_remote_instance(server.id, SRC_API, Authorised(g.oauth_user))
    return '', 204


def _asked(name: str) -> list[str]:
    """The names asked for, repeated, bracketed or joined by commas; at most MAX_ASKED."""
    values = request.args.getlist(name) + request.args.getlist(f'{name}[]')
    return [value.strip() for raw in values for value in raw.split(',') if value.strip()][:MAX_ASKED]


@bp.route('/api/v1/blocklist/status')
@signed_in(optional=True)
def blocklist_status():
    """Whether this site or the person blocks each account and host asked about. A signed-out reader has no blocks."""
    me = entities.viewer()
    accounts = {}
    for handle in _asked('accounts'):
        person = find_person(handle)
        mine = me is not None and person is not None and UserBlock.query.filter_by(
            blocker_id=me.id, blocked_id=person.id).first() is not None
        accounts[handle] = {'blockedByServer': False, 'blockedByUser': mine}
    hosts = {}
    for host in _asked('hosts'):
        server = _server(host)
        mine = me is not None and server is not None and InstanceBlock.query.filter_by(
            user_id=me.id, instance_id=server.id).first() is not None
        banned = BannedInstances.query.filter_by(domain=normalise_host(host) or host).first() is not None
        hosts[host] = {'blockedByServer': banned, 'blockedByUser': mine}
    return jsonify({'accounts': accounts, 'hosts': hosts})
