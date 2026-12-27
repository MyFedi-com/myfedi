"""PeerTube's administration, where PieFed's admin pages do the same: users, registration requests, reports (abuses),
the blocklists of accounts and servers and their subscriptions, the video blacklist and watched words; and, to read
only, comments, jobs, logs and the site's settings. What PieFed has no form of is refused in app.peertube.absent.

As in app.mastodon.admin, a token needs the admin scopes and reaches no further than the permissions the person holds
(app.oauth_server.admin_scopes); each route then asks its web page's permission on the row acted on. The tokens of
PeerTube's own password grant never carry an admin scope, as its local client is registered without one.
"""
from datetime import datetime, timedelta, timezone

from flask import g, jsonify, request
from sqlalchemy import asc, desc, false, func, or_
from sqlalchemy.orm import aliased
from werkzeug.datastructures import MultiDict

from app.extensions import db
from app.admin.forms import AddUserForm
from app.admin.routes import delete_user_account
from app.admin.scope import creatable_domains
from app.community.server_view_list import like_pattern
from app.constants import POST_TYPE_VIDEO, REPORT_STATUS_FILTERS, SRC_API
from app.local_names import local_named
from app.local_only import found_here, without_hidden_here
from app.mastodon.entities import timestamp
from app.models import ActivityPubLog, BannedInstances, Community, DefederationSubscription, Post, PostReply, ModLog, Report, User, UserRegistration, WatchedWordList, utcnow
from app.oauth_server.admin_scopes import admin_permissions
from app.peertube import bp, entities
from app.peertube.abuses import PENDING, STATE_FILTER, STATES
from app.peertube.auth import failure, signed_in
from app.branding import own_value
from app.federation_urls import domain_site_name
from app.peertube.entities import BadRequest, not_found, problem
from app.peertube.signup import signup_config
from app.peertube.creator import owner_comment
from app.peertube.me import me
from app.peertube.videos import UNLIMITED
from app.permissions import ban_refusal, domain_clause, domains_for, may_act_on_user, unban_refusal, user_access
from app.shared import admin as shared_admin
from app.shared import site_hidden, watched_words
from app.shared import user as shared_user
from app.shared.registration import approve_registration, deny_registration
from app.shared.report import admin_refusal, delete_report, ignore_report, may_delete, reopen_report, resolve_report
from app.storefront import current_storefront, primary_domain, domain_for_host, hosted_instance_ids, normalise_host
from app.utils import Authorised

USER_SORTS = {'createdAt': (asc, User.created), '-createdAt': (desc, User.created),
              'username': (asc, User.user_name), '-username': (desc, User.user_name)}
REGISTRATION_STATES = {0: {'id': 1, 'label': 'Pending'}, 1: {'id': 3, 'label': 'Accepted'}}
ACCEPTED, REJECTED, PENDING_STATE = 3, 2, 1   # PeerTube's abuse states


def _may(permission: str, writing: bool) -> bool:
    """Whether the token's scopes and the person's permissions both allow `permission`, for a read or a write."""
    return permission in admin_permissions(g.oauth_token.scope, g.oauth_user, writing)


def _may_instance_wide(permission: str, writing: bool) -> bool:
    """`_may`, and the permission held instance-wide: for what belongs to the whole instance (the server's watched
    words, the federation log), which a grant scoped to some domains never reaches, as on the web."""
    return _may(permission, writing) and user_access(permission, g.oauth_user.id)


def _forbidden():
    """The 403 for lacking the permission."""
    return problem(403, 'forbidden', 'You do not have the right to do this')


def _fields() -> dict:
    """The request's JSON object, or its form when it sent none."""
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else request.form.to_dict()


def _text(value, limit: int = 3000) -> str:
    """`value` trimmed and cut to `limit`, or '' when it is not text."""
    return value.strip()[:limit] if isinstance(value, str) else ''


def admin_user(person: User) -> dict:
    """PeerTube's User as its admin sees one: the person's own view (app.peertube.me), with the address the users page
    shows and whether the account is banned."""
    entity = me(person, with_email=True)
    entity.update({'blocked': bool(person.banned), 'emailVerified': bool(person.verified)})
    return entity


@bp.route('/api/v1/users')
@signed_in('admin:read')
def admin_users():
    """The local accounts the admin users page lists the person, by PeerTube's search, ban filter and sort."""
    people = shared_admin.accounts(g.oauth_user) if _may('administer all users', False) else None
    if people is None:
        return _forbidden()
    people = people.filter(User.ap_id.is_(None))
    if (search := request.args.get('search', '').strip()):
        people = people.filter(or_(User.user_name.ilike(f'%{search}%'), User.email.ilike(f'%{search}%')))
    if request.args.get('blocked') in ('true', 'false'):
        people = people.filter(User.banned.is_(request.args['blocked'] == 'true'))
    order, column = USER_SORTS.get(request.args.get('sort', '-createdAt'), USER_SORTS['-createdAt'])
    return entities.paged(people.order_by(order(column), order(User.id)), admin_user)


def _administered(user_id: int, permission: str = 'administer all users', writing: bool = False):
    """(account, None) for a local account the person administers, or (None, refusal): 403 without the permission, 404
    for an account out of their reach."""
    if not _may(permission, writing):
        return None, _forbidden()
    person = found_here(User, user_id)
    if person is None or person.deleted or not person.is_local() or \
            not user_access('administer all users', g.oauth_user.id, on=person):
        return None, not_found()
    return person, None


@bp.route('/api/v1/users/<int:user_id>')
@signed_in('admin:read')
def admin_user_one(user_id):
    """One local account as its admin sees it."""
    person, refusal = _administered(user_id)
    return refusal or jsonify(admin_user(person))


USER_ROLE = 2   # PeerTube's role of an account with no role, the only one an API may give


@bp.route('/api/v1/users', methods=['POST'])
@signed_in('admin:write')
def admin_user_create():
    """The add user page (AddUserForm's rules, app.shared.admin's write), on this storefront's domain, by someone who
    may add an account there, set up as the page sets one up. PeerTube's role must be User: roles are granted on the
    web. Quotas other than unlimited are refused, as PieFed keeps none per account."""
    if not _may('administer all users', True):
        return _forbidden()
    home = next((row for row in creatable_domains(g.oauth_user) if row.id == current_storefront().id), None)
    if home is None:
        return _forbidden()
    fields = _fields()
    if str(fields.get('role', USER_ROLE)) != str(USER_ROLE):
        return problem(403, 'forbidden', 'Roles are granted on the web')
    if any(fields.get(name) not in (None, UNLIMITED, str(UNLIMITED)) for name in ('videoQuota', 'videoQuotaDaily')):
        return problem(400, 'invalid_request', 'PieFed keeps no video quota per account')
    password = fields.get('password') if isinstance(fields.get('password'), str) else ''
    form = AddUserForm(formdata=MultiDict({
        'user_name': fields.get('username') if isinstance(fields.get('username'), str) else '',
        'email': fields.get('email') if isinstance(fields.get('email'), str) else '', 'password': password,
        'password2': password, 'site_domain': str(home.id or 0), 'ignore_bots': '0', 'hide_nsfw': '1',
        'hide_nsfl': '1',
    }), meta={'csrf': False})
    form.site_domain.choices = [(home.id or 0, home.domain)]   # 0: an install's default domain, which has no row
    if not form.validate():
        field, errors = next(iter(form.errors.items()))
        taken = any(word in str(errors[0]).lower() for word in ('exists', 'taken', 'in use'))
        return problem(409 if taken else 400, 'conflict' if taken else 'invalid_request', f'{field}: {errors[0]}')
    person = User()
    shared_admin.fill_new_account(person, form)
    shared_admin.save_new_account(person, form)
    return jsonify({'user': {'id': person.id, 'account': {'id': person.id}}})


@bp.route('/api/v1/users/<int:user_id>', methods=['PUT'])
@signed_in('admin:write')
def admin_user_update(user_id):
    """The admin edit page's change of what PeerTube's edit carries: `emailVerified` (the page's "Email address is
    verified", setting the account up as the page does). The address, the role and the quotas are what they are: a
    change to any is refused, as the edit page changes none of them. As on that page, no one changes an account above
    their own."""
    person, refusal = _administered(user_id, writing=True)
    if refusal:
        return refusal
    if not may_act_on_user(g.oauth_user, person, 'administer all users'):
        return _forbidden()
    fields = _fields()
    if fields.get('email') not in (None, person.email):
        return problem(400, 'invalid_request', 'An address is changed by its owner')
    if fields.get('role') not in (None, admin_user(person)['role']['id']):
        return problem(403, 'forbidden', 'Roles are granted on the web')
    if any(fields.get(name) not in (None, UNLIMITED, str(UNLIMITED)) for name in ('videoQuota', 'videoQuotaDaily')):
        return problem(400, 'invalid_request', 'PieFed keeps no video quota per account')
    if isinstance(fields.get('emailVerified'), bool) and fields['emailVerified'] != bool(person.verified):
        try:
            shared_admin.set_verified(person, fields['emailVerified'])
        except shared_admin.VerifyRefused as why:
            return problem(409, 'conflict', str(why))
        db.session.commit()
    return '', 204


@bp.route('/api/v1/users/<int:user_id>', methods=['DELETE'])
@signed_in('admin:write')
def admin_user_delete(user_id):
    """The admin users page's delete: never the first account, only by someone who administers this one."""
    person, refusal = _administered(user_id, writing=True)
    if refusal:
        return refusal
    if not shared_admin.may_delete_account(g.oauth_user, person):
        return _forbidden()
    delete_user_account(person, g.oauth_user)
    return '', 204


@bp.route('/api/v1/users/<int:user_id>/block', methods=['POST'])
@signed_in('admin:write')
def admin_user_block(user_id):
    """The profile's ban, by its rule, with PeerTube's `reason`; content is kept, as PeerTube's block keeps it."""
    person, refusal = _administered(user_id, 'ban users', writing=True)
    if refusal:
        return refusal
    why = ban_refusal(g.oauth_user, person)
    if why is not None:
        return _forbidden() if why == 'forbidden' else problem(400, 'invalid_request', why)
    try:
        shared_user.ban_user({'person_id': person.id, 'ban_ip_address': False, 'purge_content': False,
                              'reason': _text(_fields().get('reason'), 250)}, SRC_API, Authorised(g.oauth_user))
    except Exception as error:
        return failure(error)
    return '', 204


@bp.route('/api/v1/users/<int:user_id>/unblock', methods=['POST'])
@signed_in('admin:write')
def admin_user_unblock(user_id):
    """The profile's unban, by its rule ('ban users')."""
    person, refusal = _administered(user_id, 'ban users', writing=True)
    if refusal:
        return refusal
    why = unban_refusal(g.oauth_user, person)
    if why is not None:
        return _forbidden() if why == 'forbidden' else problem(400, 'invalid_request', why)
    if person.banned:
        shared_user.unban_user({'person_id': person.id}, SRC_API, Authorised(g.oauth_user))
    return '', 204


def registration(row: UserRegistration) -> dict:
    """PeerTube's UserRegistration for an application. A denied one is gone with its account, so none is Rejected."""
    person = row.user
    when = entities.timestamp(row.created_at)
    return {'id': row.id, 'state': REGISTRATION_STATES.get(row.status, REGISTRATION_STATES[0]),
            'registrationReason': row.answer or '', 'moderationResponse': None, 'username': person.user_name,
            'email': person.email or '', 'emailVerified': bool(person.verified),
            'accountDisplayName': person.display_name(), 'channelHandle': None, 'channelDisplayName': None,
            'createdAt': when, 'updatedAt': entities.timestamp(row.approved_at or row.created_at),
            'user': {'id': person.id} if row.status != 0 else None}


@bp.route('/api/v1/users/registrations')
@signed_in('admin:read')
def admin_registrations():
    """The applications the person may review, newest first unless asked, by PeerTube's search."""
    applied = shared_admin.applications(g.oauth_user) if _may('approve registrations', False) else None
    if applied is None:
        return _forbidden()
    if (search := request.args.get('search', '').strip()):
        applied = applied.filter(or_(User.user_name.ilike(f'%{search}%'), User.email.ilike(f'%{search}%')))
    order = asc if request.args.get('sort') == 'createdAt' else desc
    return entities.paged(applied.order_by(order(UserRegistration.created_at), order(UserRegistration.id)),
                          registration)


@bp.route('/api/v1/users/registrations/<int:registration_id>/<any(accept, reject):_kind>', methods=['POST'])
@signed_in('admin:write')
def admin_registration_decided(registration_id, _kind):
    """The queue's approve or deny (app.shared.registration), of a waiting application. PeerTube's moderation
    response is not kept, and a denial removes the account, as the queue's does."""
    if not _may('approve registrations', True):
        return _forbidden()
    row = db.session.get(UserRegistration, registration_id)
    applicant = found_here(User, row.user_id) if row is not None else None
    if applicant is None or not shared_admin.may_decide_application(g.oauth_user, applicant):
        return not_found()
    decided = (approve_registration if _kind == 'accept' else deny_registration)(applicant, g.oauth_user)
    return ('', 204) if decided else problem(400, 'invalid_request', 'This registration is not pending')


@bp.route('/api/v1/users/registrations/<int:registration_id>', methods=['DELETE'])
@signed_in('admin:write')
def admin_registration_delete(registration_id):
    """A decided application's record removed. One still waiting is refused: with its record gone the account would
    sign in unapproved."""
    if not _may('approve registrations', True):
        return _forbidden()
    applied = shared_admin.applications(g.oauth_user)
    row = applied.filter(UserRegistration.id == registration_id).first() if applied is not None else None
    if row is None:
        return not_found()
    if row.status <= 0:
        return problem(409, 'conflict', 'Accept or reject this registration first')
    db.session.delete(row)
    db.session.commit()
    return '', 204


def admin_abuse(row: Report) -> dict:
    """PeerTube's Abuse as its moderators see it: the account that filed it and the account it is about. A reporter
    hidden here is left out."""
    reporter = shared_admin.shown_reporter(row)
    flagged = db.session.get(User, row.suspect_user_id) if row.suspect_user_id else None
    return {'id': row.id, 'reason': row.description or row.reasons or '', 'predefinedReasons': [],
            'reporterAccount': entities.account(reporter) if reporter is not None else None,
            'state': STATES.get(row.status, PENDING), 'moderationComment': None, 'video': None, 'comment': None,
            'flaggedAccount': entities.account(flagged) if flagged is not None else None,
            'countReportsForReporter': None, 'countReportsForReportee': None, 'countMessages': 0,
            'createdAt': entities.timestamp(row.created_at),
            'updatedAt': entities.timestamp(row.updated or row.created_at)}


QUEUE_STATES = {'1': 'open', '2': 'ignored', '3': 'resolved'}


@bp.route('/api/v1/abuses')
@signed_in('admin:read')
def admin_abuses():
    """The admin reports queue, by PeerTube's state (every state unless asked), newest first."""
    queue = shared_admin.reports(g.oauth_user, QUEUE_STATES.get(request.args.get('state', ''), 'any')) \
        if _may('administer all users', False) else None
    if queue is None:
        return _forbidden()
    if (wanted := request.args.get('id', '')).isdigit() and len(wanted) <= 9:
        queue = queue.filter(Report.id == int(wanted))
    return entities.paged(queue, admin_abuse)


@bp.route('/api/v1/abuses/<int:abuse_id>', methods=['PUT'])
@signed_in('admin:write')
def admin_abuse_update(abuse_id):
    """A moderator's decision, as the queue's: Accepted is its resolve (with the comment as the modlog's note),
    Rejected its ignore, both of an open report; Pending reopens a closed one (the queue's Reopen)."""
    if not _may('administer all users', True):
        return _forbidden()
    report = shared_admin.report_of(g.oauth_user, abuse_id)
    if report is None:
        return not_found()
    if admin_refusal(g.oauth_user, report) is not None:
        return _forbidden()
    fields = _fields()
    state = fields.get('state')
    is_open = report.status in REPORT_STATUS_FILTERS['open']
    if state == PENDING_STATE and not is_open:
        reopen_report(report, g.oauth_user)
        return '', 204
    if state not in (ACCEPTED, REJECTED) or not is_open:
        return problem(400, 'invalid_request', 'An open report is accepted or rejected, a closed one reopened')
    if state == ACCEPTED:
        resolve_report(report, also_resolve_others=False, actor=g.oauth_user,
                       note=_text(fields.get('moderationComment'), 250))
    else:
        ignore_report(report, g.oauth_user)
    return '', 204


@bp.route('/api/v1/abuses/<int:abuse_id>', methods=['DELETE'])
@signed_in('admin:write')
def admin_abuse_delete(abuse_id):
    """The queue's delete of a report, which keeps it as evidence (app.shared.report.delete_report): an
    instance-wide holder's alone, never of a report about themselves or an account above them."""
    if not _may('administer all users', True):
        return _forbidden()
    report = shared_admin.report_of(g.oauth_user, abuse_id)
    if report is None:
        return not_found()
    if not may_delete(g.oauth_user) or admin_refusal(g.oauth_user, report) is not None:
        return _forbidden()
    delete_report(report, g.oauth_user)
    return '', 204


def _named_account(name: str) -> User | None:
    """The account PeerTube's `accountName` names (`name`, or `name@host`), as shown here; nothing is fetched."""
    name = (name or '').strip().lstrip('@').lower()
    if not name or len(name) > 255:
        return None
    if '@' in name and domain_for_host(name.split('@', 1)[1]) is None:
        person = User.query.filter(func.lower(User.ap_id) == name, User.deleted.is_(False)).first()
    else:
        local, _sep, host = name.partition('@')
        person = User.query.filter(User.ap_id.is_(None), User.deleted.is_(False),
                                   local_named(User, local, domain_for_host(host) if host else primary_domain())).first()
    return found_here(User, person.id) if person is not None else None


def account_block(person: User) -> dict:
    """PeerTube's AccountBlock: the account the server blocks, by the first account, which speaks for it."""
    return {'byAccount': entities.account(db.session.get(User, 1)), 'blockedAccount': entities.account(person),
            'createdAt': entities.timestamp(person.created or entities.EPOCH)}


@bp.route('/api/v1/server/blocklist/accounts')
@signed_in('admin:read')
def admin_account_blocks():
    """The banned accounts the users page lists the person."""
    people = shared_admin.accounts(g.oauth_user) if _may('ban users', False) else None
    if people is None:
        return _forbidden()
    people = people.filter(User.banned.is_(True))
    if (search := request.args.get('search', '').strip()):
        people = people.filter(User.user_name.ilike(f'%{search}%'))
    order = asc if request.args.get('sort') == 'createdAt' else desc
    return entities.paged(people.order_by(order(User.created), order(User.id)), account_block)


@bp.route('/api/v1/server/blocklist/accounts', methods=['POST'])
@signed_in('admin:write')
def admin_account_block():
    """The profile's ban of the account named, by its rule; content kept."""
    if not _may('ban users', True):
        return _forbidden()
    person = _named_account(_fields().get('accountName') if isinstance(_fields().get('accountName'), str) else '')
    if person is None:
        return not_found()
    if person.banned:
        return problem(409, 'already_exists', 'This account is already blocked')
    why = ban_refusal(g.oauth_user, person)
    if why is not None:
        return _forbidden() if why == 'forbidden' else problem(400, 'invalid_request', why)
    shared_user.ban_user({'person_id': person.id, 'ban_ip_address': False, 'purge_content': False, 'reason': ''},
                         SRC_API, Authorised(g.oauth_user))
    return '', 204


@bp.route('/api/v1/server/blocklist/accounts/<account_name>', methods=['DELETE'])
@signed_in('admin:write')
def admin_account_unblock(account_name):
    """The profile's unban of the account named, by its rule."""
    if not _may('ban users', True):
        return _forbidden()
    person = _named_account(account_name)
    if person is None or not person.banned:
        return not_found()
    why = unban_refusal(g.oauth_user, person)
    if why is not None:
        return _forbidden() if why == 'forbidden' else problem(400, 'invalid_request', why)
    shared_user.unban_user({'person_id': person.id}, SRC_API, Authorised(g.oauth_user))
    return '', 204


def _may_federate(writing: bool) -> bool:
    """Whether the person may change the instance's blocklist, which takes the permission instance-wide."""
    return _may('change instance settings', writing) and shared_admin.may_change_federation(g.oauth_user)


def server_block(row: BannedInstances) -> dict:
    """PeerTube's ServerBlock: the admin who made it, when the bare name the page keeps names a default-domain
    account, else the first account, which speaks for the instance."""
    # The page keeps a bare name, read as an account of the primary domain
    by = User.query.filter(User.ap_id.is_(None), User.deleted.is_(False),
                           local_named(User, row.initiator, primary_domain())).first() if row.initiator else None
    return {'byAccount': entities.account(by or db.session.get(User, 1)), 'blockedServer': {'host': row.domain},
            'createdAt': entities.timestamp(row.created_at)}


@bp.route('/api/v1/server/blocklist/servers')
@signed_in('admin:read')
def admin_server_blocks():
    """The servers blocked by an admin here, without a subscription's."""
    if not _may_federate(False):
        return _forbidden()
    blocks = shared_admin.instance_blocks()
    if (search := request.args.get('search', '').strip()):
        blocks = blocks.filter(BannedInstances.domain.ilike(f'%{search}%'))
    order = asc if request.args.get('sort') == 'createdAt' else desc
    return entities.paged(blocks.order_by(order(BannedInstances.created_at), order(BannedInstances.id)), server_block)


@bp.route('/api/v1/server/blocklist/servers', methods=['POST'])
@signed_in('admin:write')
def admin_server_block():
    """A server added to the federation page's blocklist, as its save adds one (its modlog entry and its cache)."""
    if not _may_federate(True):
        return _forbidden()
    domain = shared_admin.normalised_domain(_fields().get('host'))
    if domain is None:
        return problem(400, 'invalid_request', 'host is not a host')
    if domain_for_host(domain) is not None:
        return problem(400, 'invalid_request', 'A host of this site cannot be blocked')
    if shared_admin.instance_blocks().filter(BannedInstances.domain == domain).first() is not None:
        return problem(409, 'already_exists', 'This server is already blocked')
    shared_admin.block_instance(g.oauth_user, domain)
    return '', 204


@bp.route('/api/v1/server/blocklist/servers/<domain>', methods=['DELETE'])
@signed_in('admin:write')
def admin_server_unblock(domain):
    """Take a server off the blocklist, as the federation page does."""
    if not _may_federate(True):
        return _forbidden()
    host = normalise_host(domain.strip()) if domain.strip() else ''
    if not host or shared_admin.instance_blocks().filter(BannedInstances.domain == host).first() is None:
        return not_found()
    shared_admin.unblock_instance(g.oauth_user, host)
    return '', 204


def blacklisted(post: Post) -> dict:
    """PeerTube's VideoBlacklist. Hiding here never withdraws the post from other servers, so `unfederated` is false."""
    return {'id': post.id, 'createdAt': timestamp(post.site_hidden_at), 'updatedAt': timestamp(post.site_hidden_at),
            'reason': post.site_hidden_reason or None, 'internalNote': None, 'unfederated': False, 'type': 1,
            'video': entities.video(post)}


@bp.route('/api/v1/videos/blacklist')
@signed_in('admin:read')
def admin_video_blacklist():
    """The videos hidden from the site in the communities of the domains the person may show them again on, newest first
    (`sort=createdAt` oldest first), by PeerTube's `search` of their names. `type=2`, automatic blocks, lists none."""
    if not _may(site_hidden.PERMISSION, False):
        return _forbidden()
    query = site_hidden.hidden_posts(domains_for(site_hidden.PERMISSION, g.oauth_user.id)).filter(
        Post.type == POST_TYPE_VIDEO)
    if request.args.get('type') == '2':
        query = query.filter(false())
    if request.args.get('sort') == 'createdAt':
        query = query.order_by(None).order_by(asc(Post.site_hidden_at), asc(Post.id))
    if (search := request.args.get('search', '').strip()[:100]):
        query = query.filter(Post.title.ilike(like_pattern(search), escape='\\'))
    return entities.paged(query, blacklisted)


@bp.route('/api/v1/videos/<video_id>/blacklist', methods=['POST'])
@signed_in('admin:write')
def admin_video_blacklist_add(video_id):
    """Hide a video from the site, with PeerTube's reason. `unfederate` is accepted and has no effect: a hidden post
    stays on other servers (the entity says so)."""
    if not _may(site_hidden.PERMISSION, True):
        return _forbidden()
    post = entities.find_video(video_id)
    if post is None:
        return not_found()
    if not site_hidden.may_hide(g.oauth_user, post):
        return _forbidden()
    site_hidden.hide(post, g.oauth_user, _text(_fields().get('reason'), site_hidden.REASON_LIMIT))
    return '', 204


def _blacklisted_video(video_id) -> Post | None:
    """The hidden video `video_id` (an id or a uuid) names, if the person may show it again; None for one that is not
    hidden, not theirs to act on, not a video, or nobody's alike."""
    post = site_hidden.hidden_post(g.oauth_user, entities.post_id_of(video_id))
    return post if post is not None and post.type == POST_TYPE_VIDEO else None


@bp.route('/api/v1/videos/<video_id>/blacklist', methods=['PUT'])
@signed_in('admin:write')
def admin_video_blacklist_update(video_id):
    """Change the reason a hidden video was hidden for."""
    if not _may(site_hidden.PERMISSION, True):
        return _forbidden()
    post = _blacklisted_video(video_id)
    if post is None:
        return not_found()
    site_hidden.update_reason(post, _text(_fields().get('reason'), site_hidden.REASON_LIMIT))
    return '', 204


@bp.route('/api/v1/videos/<video_id>/blacklist', methods=['DELETE'])
@signed_in('admin:write')
def admin_video_blacklist_remove(video_id):
    """Show a hidden video again."""
    if not _may(site_hidden.PERMISSION, True):
        return _forbidden()
    post = _blacklisted_video(video_id)
    if post is None:
        return not_found()
    site_hidden.show(post, g.oauth_user)
    return '', 204


def watched_list(row: WatchedWordList) -> dict:
    """A list of watched words as PeerTube's."""
    return {'id': row.id, 'listName': row.list_name, 'words': list(row.words), 'subscriptionUrl': None,
            'createdAt': timestamp(row.created_at), 'updatedAt': timestamp(row.updated_at)}


def _words_refused(why: watched_words.WordsRefused):
    """A refused list in PeerTube's shape: 409 for a conflict, else 400."""
    return problem(409 if why.conflict else 400, 'conflict' if why.conflict else 'invalid_request', str(why))


@bp.route('/api/v1/watched-words/server/lists')
@signed_in('admin:read')
def admin_watched_lists():
    """The server's lists of watched words."""
    if not _may_instance_wide(watched_words.PERMISSION, False):
        return _forbidden()
    rows = watched_words.lists().all()
    return jsonify({'total': len(rows), 'data': [watched_list(row) for row in rows]})


@bp.route('/api/v1/watched-words/server/lists', methods=['POST'])
@signed_in('admin:write')
def admin_watched_list_create():
    """Add a list."""
    if not _may_instance_wide(watched_words.PERMISSION, True):
        return _forbidden()
    fields = _fields()
    try:
        row = watched_words.create_list(g.oauth_user, fields.get('listName'), fields.get('words'))
    except watched_words.WordsRefused as why:
        return _words_refused(why)
    return jsonify({'watchedWordsList': {'id': row.id}})


@bp.route('/api/v1/watched-words/server/lists/<int:list_id>', methods=['PUT'])
@signed_in('admin:write')
def admin_watched_list_update(list_id):
    """Change a list's name or words."""
    if not _may_instance_wide(watched_words.PERMISSION, True):
        return _forbidden()
    row = watched_words.find_list(list_id)
    if row is None:
        return not_found()
    fields = _fields()
    try:
        watched_words.update_list(row, fields.get('listName'), fields.get('words'))
    except watched_words.WordsRefused as why:
        return _words_refused(why)
    return '', 204


@bp.route('/api/v1/watched-words/server/lists/<int:list_id>', methods=['DELETE'])
@signed_in('admin:write')
def admin_watched_list_delete(list_id):
    """Delete a list."""
    if not _may_instance_wide(watched_words.PERMISSION, True):
        return _forbidden()
    row = watched_words.find_list(list_id)
    if row is None:
        return not_found()
    watched_words.delete_list(row)
    return '', 204


@bp.route('/api/v1/automatic-tags/server/available')
@signed_in('admin:read')
def admin_available_tags():
    """Every automatic tag a comment or video can carry."""
    if not _may_instance_wide(watched_words.PERMISSION, False):
        return _forbidden()
    return jsonify({'available': watched_words.available_tags()})


@bp.route('/api/v1/automatic-tags/policies/server/videos')
@signed_in('admin:read')
def admin_video_tag_policies():
    """No tag blocks a video here: tags only mark content for review."""
    if not _may_instance_wide(watched_words.PERMISSION, False):
        return _forbidden()
    return jsonify({'autoBlock': []})


@bp.route('/api/v1/automatic-tags/policies/server/videos', methods=['PUT'])
@signed_in('admin:write')
def admin_video_tag_policies_update():
    """Always refused: a tag blocks nothing here."""
    if not _may_instance_wide(watched_words.PERMISSION, True):
        return _forbidden()
    return problem(403, 'forbidden', 'Automatic tags only mark content for review here; a video is hidden by a '
                                     'moderator (the blacklist)')


TAG_SCAN = 500   # the newest comments a tag filter looks through, as tags are computed, not stored


@bp.route('/api/v1/videos/comments')
@signed_in('admin:read')
def admin_video_comments():
    """The comments on videos in the communities of the domains where the person may remove content, newest first,
    as PeerTube's moderators see them, with their automatic tags. `search`, `searchAccount`, `searchVideo`,
    `videoId`, `videoChannelId`, `isLocal` and `onLocalVideo` narrow the query; `autoTagOneOf` keeps those carrying
    one of the tags, among the newest 500 the rest leaves."""
    if not _may(site_hidden.PERMISSION, False):
        return _forbidden()
    query = (PostReply.query.join(Post, Post.id == PostReply.post_id)
             .join(Community, Community.id == Post.community_id)
             .filter(Post.type == POST_TYPE_VIDEO, Post.deleted == False, PostReply.deleted == False,   # noqa: E712
                     domain_clause(Community.site_domain_id, domains_for(site_hidden.PERMISSION, g.oauth_user.id))))
    query = without_hidden_here(query, PostReply, True)
    args = request.args
    if (text := args.get('search', '').strip()[:100]):
        query = query.filter(PostReply.body.ilike(like_pattern(text), escape='\\'))
    if (text := args.get('searchAccount', '').strip()[:100]):
        author = aliased(User)
        query = query.join(author, author.id == PostReply.user_id).filter(
            author.user_name.ilike(like_pattern(text), escape='\\'))
    if (text := args.get('searchVideo', '').strip()[:100]):
        query = query.filter(Post.title.ilike(like_pattern(text), escape='\\'))
    if (wanted := args.get('videoId', '')) != '':
        query = query.filter(Post.id == (entities.post_id_of(wanted) or 0))
    if (wanted := args.get('videoChannelId', '')) != '':
        query = query.filter(Post.community_id == (int(wanted) if wanted.isdigit() and len(wanted) <= 9 else 0))
    for name, column in (('isLocal', PostReply.instance_id), ('onLocalVideo', Post.instance_id)):
        flag = args.get(name, '').lower()
        if flag in ('true', 'false'):
            local = column.in_(hosted_instance_ids())
            query = query.filter(local if flag == 'true' else ~local)
    query = query.order_by(desc(PostReply.posted_at), desc(PostReply.id))
    tags = watched_words.tagger()
    wanted_tags = {tag for tag in args.getlist('autoTagOneOf') if tag}
    if not wanted_tags:
        return entities.paged(query, lambda reply: _tagged_comment(reply, tags))
    start, count = entities.window()
    found = [reply for reply in query.limit(TAG_SCAN).all()
             if wanted_tags.intersection(tags(reply.body, reply.body_html))]
    return jsonify({'total': len(found), 'data': [_tagged_comment(reply, tags) for reply in found[start:start + count]]})


def _tagged_comment(reply: PostReply, tags) -> dict:
    """A comment with the automatic tags `tags` computes for it."""
    entity = owner_comment(reply)
    entity['automaticTags'] = tags(reply.body, reply.body_html)
    return entity


def blocklist_subscription(row: DefederationSubscription) -> dict:
    """PeerTube's BlocklistSubscription. A subscription here mutes servers only, never accounts; it keeps no dates of
    its own, so its last sync is when its newest ban arrived (none before the first download)."""
    muted, last = db.session.query(func.count(BannedInstances.id), func.max(BannedInstances.created_at)).filter(
        BannedInstances.subscription_id == row.id).one()
    return {'id': row.id, 'name': row.domain, 'url': f'https://{row.domain}/api/v3/federated_instances',
            'mutedAccountsCount': 0, 'mutedServersCount': muted, 'lastSyncAt': timestamp(last) if last else None,
            'createdAt': timestamp(last) if last else None, 'updatedAt': timestamp(last) if last else None}


@bp.route('/api/v1/server/blocklist/subscriptions')
@signed_in('admin:read')
def admin_blocklist_subscriptions():
    """The lists of blocked servers this instance subscribes to."""
    if not _may_federate(False):
        return _forbidden()
    rows = shared_admin.defederation_subscriptions()
    if (search := request.args.get('search', '').strip()[:100]):
        rows = rows.filter(DefederationSubscription.domain.ilike(like_pattern(search), escape='\\'))
    if request.args.get('sort') == '-createdAt':
        rows = rows.order_by(None).order_by(desc(DefederationSubscription.id))
    return entities.paged(rows, blocklist_subscription)


@bp.route('/api/v1/server/blocklist/subscriptions', methods=['POST'])
@signed_in('admin:write')
def admin_blocklist_subscribe():
    """A subscription to another server's list of blocked servers, by its domain or a URL on it, as the federation
    page's field adds one: the server's bans are downloaded and kept in step."""
    if not _may_federate(True):
        return _forbidden()
    domain = shared_admin.subscription_domain(_fields().get('url'))
    if domain is None:
        return problem(400, 'invalid_request', 'url is not a server')
    if domain_for_host(domain) is not None:
        return problem(400, 'invalid_request', "This site's own list cannot be subscribed to")
    if any(shared_admin.subscription_domain(row.domain) == domain
           for row in shared_admin.defederation_subscriptions()):
        return problem(409, 'already_exists', 'This list is already subscribed to')
    return jsonify(blocklist_subscription(shared_admin.subscribe_defederation(g.oauth_user, domain)))


@bp.route('/api/v1/server/blocklist/subscriptions/<int:subscription_id>', methods=['DELETE'])
@signed_in('admin:write')
def admin_blocklist_unsubscribe(subscription_id):
    """Drop a subscription, as the federation page does."""
    if not _may_federate(True):
        return _forbidden()
    row = db.session.get(DefederationSubscription, subscription_id) if subscription_id <= 2 ** 31 - 1 else None
    if row is None:
        return not_found()
    shared_admin.unsubscribe_defederation(g.oauth_user, row)
    return '', 204


LOG_LIMIT = 500   # the most entries one read answers
JOB_STATES = {'completed': 'success', 'failed': 'failure', 'active': False, 'waiting': False,
              'delayed': False}


def _moment(name: str, default):
    """The `name` argument as a naive UTC datetime, or `default` when absent; BadRequest when it does not parse."""
    raw = request.args.get(name, '').strip()
    if not raw:
        return default
    try:
        moment = datetime.fromisoformat(raw.replace('Z', '+00:00'))
    except ValueError:
        raise BadRequest(name)
    return moment.astimezone(timezone.utc).replace(tzinfo=None) if moment.tzinfo else moment


def job(row: ActivityPubLog) -> dict:
    """An outgoing delivery as PeerTube's Job. Its activity is named, not copied: the Activities page opens it."""
    state = 'completed' if row.result == 'success' else 'failed'
    return {'id': row.id, 'state': state, 'type': 'activitypub-http-broadcast',
            'data': {'activityId': row.activity_id, 'activityType': row.activity_type},
            'error': {'message': row.exception_message} if state == 'failed' and row.exception_message else None,
            'createdAt': timestamp(row.created_at), 'processedOn': timestamp(row.created_at),
            'finishedOn': timestamp(row.created_at), 'canCancel': False}


@bp.route('/api/v1/jobs/<any(active, completed, failed, waiting, delayed):_kind>')
@signed_in('admin:read')
def admin_jobs(_kind):
    """The Activities page's outgoing activities, newest first, by PeerTube's state: done ones are completed or failed;
    none is ever waiting, active or delayed here, as the page keeps only what was sent. The log is the whole instance's,
    so the permission must be held instance-wide."""
    if not _may_instance_wide('change instance settings', False):
        return _forbidden()
    result = JOB_STATES[_kind]
    rows = ActivityPubLog.query.filter(ActivityPubLog.direction == 'out')
    if result is False or request.args.get('jobType', 'activitypub-http-broadcast') != 'activitypub-http-broadcast':
        rows = rows.filter(false())
    else:
        rows = rows.filter(ActivityPubLog.result == result)
    order = asc if request.args.get('sort') == 'createdAt' else desc
    return entities.paged(rows.order_by(order(ActivityPubLog.created_at), order(ActivityPubLog.id)), job)


@bp.route('/api/v1/server/logs')
@signed_in('admin:read')
def admin_logs():
    """The Activities page's entries between `startDate` (by default a day ago) and `endDate`, oldest first, at most
    500, as PeerTube's log lines: a failure at level error, the rest info. `level=error` keeps the failures. The log is
    the whole instance's, so the permission must be held instance-wide."""
    if not _may_instance_wide('change instance settings', False):
        return _forbidden()
    start = _moment('startDate', utcnow() - timedelta(days=1))
    end = _moment('endDate', None)
    rows = ActivityPubLog.query.filter(ActivityPubLog.created_at >= start)
    if end is not None:
        rows = rows.filter(ActivityPubLog.created_at <= end)
    if request.args.get('level') in ('error', 'audit'):
        rows = rows.filter(ActivityPubLog.result == 'failure')
    rows = rows.order_by(asc(ActivityPubLog.created_at), asc(ActivityPubLog.id)).limit(LOG_LIMIT)
    return jsonify([{'level': 'error' if row.result == 'failure' else 'info', 'timestamp': timestamp(row.created_at),
                     'label': 'activitypub', 'direction': row.direction, 'activityType': row.activity_type,
                     'activityId': row.activity_id,
                     'message': row.exception_message or f'{row.direction} {row.activity_type}: {row.result}'}
                    for row in rows])


@bp.route('/api/v1/server/audit-logs')
@signed_in('admin:read')
def admin_audit_logs():
    """The modlog's admin entries the person may read on its page ('view modlog', on their domains), between
    `startDate` (by default a week ago) and `endDate`, oldest first, at most 500."""
    if not _may('view modlog', False):
        return _forbidden()
    start = _moment('startDate', utcnow() - timedelta(days=7))
    end = _moment('endDate', None)
    rows = ModLog.query.filter(ModLog.type == 'admin', ModLog.created_at >= start,
                               domain_clause(ModLog.site_domain_id, domains_for('view modlog', g.oauth_user.id)))
    if end is not None:
        rows = rows.filter(ModLog.created_at <= end)
    rows = rows.order_by(asc(ModLog.created_at), asc(ModLog.id)).limit(LOG_LIMIT).all()
    actors = {user.id: user for user in User.query.filter(User.id.in_({row.user_id for row in rows if row.user_id}))}
    return jsonify([{'level': 'audit', 'timestamp': timestamp(row.created_at), 'domain': 'modlog',
                     'action': row.action, 'user': actors[row.user_id].user_name if row.user_id in actors else None,
                     'message': str(ModLog.action_map.get(row.action, row.action)) + (
                         f': {row.reason}' if row.reason else '')} for row in rows])


@bp.route('/api/v1/config/custom')
@signed_in('admin:read')
def admin_custom_config():
    """The settings PeerTube's admin edits, read-only, as this domain's site profile and registration hold them;
    they are changed on the web's admin pages (writing stays refused)."""
    domain = current_storefront()
    if not (_may('change instance settings', False) and
            user_access('change instance settings', g.oauth_user.id, on=domain)):
        return _forbidden()
    signup = signup_config()
    return jsonify({
        'instance': {'name': domain_site_name(domain, g.site) or domain.domain,
                     'shortDescription': own_value(domain, 'description') or '',
                     'description': own_value(domain, 'about') or '',
                     'terms': own_value(domain, 'legal_information') or '', 'codeOfConduct': '',
                     'creationReason': '', 'moderationInformation': '', 'administrator': '',
                     'maintenanceLifetime': '', 'businessModel': '', 'hardwareInformation': '', 'languages': [],
                     'categories': [], 'isNSFW': False, 'defaultNSFWPolicy': 'do_not_list', 'serverCountry': '',
                     'support': {'text': ''}, 'social': {'externalLink': '', 'mastodonLink': '', 'blueskyLink': '',
                                                         'xLink': ''},
                     'defaultClientRoute': '/videos/trending', 'customizations': {'javascript': '', 'css': ''}},
        'signup': {'enabled': bool(signup.get('allowed')), 'limit': -1,
                   'requiresApproval': bool(signup.get('requiresApproval')),
                   'requiresEmailVerification': bool(signup.get('requiresEmailVerification'))},
        'import': {'videos': {'http': {'enabled': False}, 'torrent': {'enabled': False}},
                   'videoChannelSynchronization': {'enabled': False}},
        'autoBlacklist': {'videos': {'ofUsers': {'enabled': False}}},
        'contactForm': {'enabled': False},
        'user': {'videoQuota': UNLIMITED, 'videoQuotaDaily': UNLIMITED},
    })
