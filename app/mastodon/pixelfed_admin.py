"""Pixelfed's admin API (`/api/admin/*`, which the admin screens of Pixelfed's app call), mapped onto what PieFed's
admin pages do, as Mastodon's (app.mastodon.admin) and PeerTube's (app.peertube.admin) are (owner instruction
2026-11-30; spec 2026-11-30-peertube-pixelfed-completion §11.4).

A token reaches it only with the admin scopes, which are granted to a person holding the role an admin maps them to,
and reach no further than that role's permissions the person holds (app.oauth_server.admin_scopes). Pixelfed answers
anyone else 404, as it answers a person who is no admin or a token without `admin:read` or `admin:write`. Each route
then asks the permission its web page asks, on the row acted on, and writes through that page's code
(app.shared.admin, app.shared.report):

- mod-reports: the admin reports queue ('administer all users'); its ignore is the queue's;
- users: the admin users page's local accounts ('administer all users'); a deletion is the users page's;
- profiles: every account the users page lists, remote ones too ('administer all users');
- instances: the instances page ('change instance settings'); a ban is the federation page's blocklist;
- stats: the counts of those pages, each as the person may see it, and the posts NodeInfo publishes.

What PieFed keeps none of is answered as a Pixelfed with none answers: no autospam is ever flagged, so its list is
empty and no entry is found; the configuration screen is Pixelfed's config cache, answered 400 as a Pixelfed with it
off. Moderation PieFed has no form of (an account or instance unlisted, put behind a content warning or stripped of
links, an address marked checked, counts recounted) is refused (422), never answered as done. The rest of
`/api/admin/*` stays refused in app.mastodon.pixelfed_more. Ids come in the query string and the body, never the path,
so each is looked up through what the page lists, and one hidden here, out of reach or held by nobody answers alike.

Shapes are Pixelfed's server's (v0.15.2): AdminApiController, AdminUser, AdminInstance."""
from datetime import timedelta
from urllib.parse import urlencode

from flask import g, jsonify, request
from sqlalchemy import asc, desc, false, func, or_, true

from app.extensions import db
from app.activitypub.util import local_posts
from app.admin.routes import delete_user_account
from app.community.server_view_list import like_pattern
from app.constants import REPORT_TYPE_POST, REPORT_TYPE_REPLY, REPORT_TYPE_USER, SRC_API, VISIBILITY_PUBLIC, \
    VISIBILITY_UNLISTED
from app.local_names import local_clause
from app.mastodon import bp
from app.mastodon.entities import account, timestamp
from app.mastodon.ids import find_status
from app.mastodon.pixelfed import REPORT_TYPES
from app.mastodon.readable import readable
from app.mastodon.statuses import Page
from app.models import BannedInstances, Instance, Post, PostReply, Report, User, UserTotpSecret, utcnow
from app.oauth_server.admin_scopes import admin_permissions
from app.oauth_server.protect import require_oauth
from app.permissions import may_act_on_content, user_access
from app.shared import account_state
from app.shared import admin as shared_admin
from app.shared.post import apply_post_labels, mod_remove_post, unlist_post
from app.shared.registration import pending_application
from app.shared.report import admin_refusal, ignore_report, resolve_report
from app.storefront import current_storefront, domain_base_url, domain_for_host, hidden_instance_ids, \
    hosted_instance_ids
from app.utils import Authorised

REPORTS_PAGE, USERS_PAGE, INSTANCES_PAGE, PROFILES_PAGE = 6, 10, 10, 20   # Pixelfed's
MOST_PAGES = 10_000   # a page number past this lists nothing anyone could page to
PIXELFED_KINDS = (REPORT_TYPE_USER, REPORT_TYPE_POST, REPORT_TYPE_REPLY)   # a profile's or a status's
STATUS_CLASS, PROFILE_CLASS = 'App\\Status', 'App\\Profile'
REPORT_ACTIONS = ('ignore', 'cw', 'unlist')
USER_ACTIONS = ('unlisted', 'cw', 'no_autolink', 'refresh_stats', 'verify_email', 'delete')
AUTOSPAM_ACTIONS = ('dismiss', 'approve', 'dismiss-all', 'approve-all', 'delete-post', 'delete-account')
INSTANCE_KEYS = ('unlisted', 'auto_cw', 'banned')
INSTANCE_FILTERS = ('all', 'unlisted', 'auto_cw', 'banned')
INSTANCE_SORTS = ('id', 'status_count', 'user_count', 'domain')
PROFILE_SORTS = ('id', 'followers_count', 'status_count')
NO_FORM = {
    'no_autolink': 'PieFed does not strip the links of an account',
    'refresh_stats': "PieFed keeps an account's counts as they change, with nothing to recount",
    'auto_cw': "PieFed does not put an instance's posts behind a content warning",
}
# A post's moderation (moderate/post, and a report's cw and unlist): the permission each asks on the post, as the
# web asks it for the same change (the label form, the removal); never on an admin's post (Pixelfed's rule, RB6)
MARKS = {'cw': 'moderate all communities', 'unlist': 'moderate all communities',
         'mark-unlisted': 'moderate all communities', 'delete': 'remove and restore content',
         'mark-spammer': 'moderate all communities'}
NO_POST_FORM = {'cw': 'Only a post is put behind a content warning here', 'unlist': 'Only a post is unlisted here'}
REPORT_NOTES = {'cw': 'Marked sensitive', 'unlist': 'Unlisted'}
POST_ACTIONS = ('cw', 'mark-public', 'mark-unlisted', 'mark-private', 'mark-spammer', 'delete')
WIDER = 'Nothing here widens who may see a post'
PRIVATE = "A moderator does not make someone's post followers-only here: unlist it, or remove it"
AT_ADMINS = 'Cannot moderate admin accounts'


def _post_refusal(post: Post, permission: str):
    """Why the person may not moderate `post` with `permission`, as Pixelfed answers it, or None: the token's role
    must hold it (the admin scopes reach no further), and the person must hold it on the post."""
    if permission not in _held(writing=True):
        return _refused('This action is not allowed', 403)
    if post.author is not None and post.author.is_local() and post.author.is_admin() and \
            post.user_id != g.oauth_user.id:
        return _refused(AT_ADMINS, 400)
    if not may_act_on_content(g.oauth_user, post, permission):
        return _refused('This action is not allowed', 403)
    return None


def _refused(reason: str, status: int = 422):
    return jsonify({'error': reason}), status


def _not_found():
    return _refused('Record not found', 404)


def _held(writing: bool = False) -> set[str]:
    """The permissions the token may use: the admin scopes' role's that the person holds (none without the scopes)."""
    return admin_permissions(g.oauth_token.scope, g.oauth_user, writing)


def _fields() -> dict:
    """The request's fields: a JSON body or a form, over the query string, as Laravel's `input` reads them."""
    fields = {**request.args.to_dict(), **request.form.to_dict()}
    body = request.get_json(silent=True)
    if isinstance(body, dict):
        fields.update(body)
    return fields


def _truthy(value) -> bool | None:
    """PHP's FILTER_VALIDATE_BOOLEAN of `value`, None for a value that is neither."""
    text = str(value).strip().lower()
    return True if text in ('1', 'true', 'on', 'yes') else False if text in ('0', 'false', 'off', 'no') else None


def _page_number() -> int | None:
    """Laravel's `page`, from 1; None for one past any page there could be."""
    raw = request.args.get('page', '1')
    number = int(raw) if raw.isdigit() and len(raw) <= 9 else 1
    return max(number, 1) if number <= MOST_PAGES else None


def _cursor_page(query, column, order, per_page: int, path: str, entity, position=int):
    """Laravel's cursor page of `query` by `column` (unique) in `order` (asc or desc): `cursor` is the position the
    page starts after, never a row looked up; a cursor that is no position is refused, as Laravel refuses one it
    cannot decode. Answered as a resource collection: `data`, `links` and `meta`."""
    raw = request.args.get('cursor', '')
    if raw:
        try:
            after = position(raw) if len(raw) <= 256 else None
        except ValueError:
            after = None
        if after is None:
            return _refused('cursor is not a position', 400)
        query = query.filter(column > after if order is asc else column < after)
    rows = query.order_by(order(column)).limit(per_page + 1).all()
    shown, more = rows[:per_page], len(rows) > per_page
    following = str(getattr(shown[-1], column.key)) if more else None
    base = domain_base_url(current_storefront()) + path
    kept = [(name, value) for name, value in request.args.items(multi=True) if name != 'cursor']
    return jsonify({'data': [entity(row) for row in shown],
                    'links': {'first': None, 'last': None, 'prev': None,
                              'next': f'{base}?{urlencode(kept + [("cursor", following)])}' if following else None},
                    'meta': {'path': base, 'per_page': per_page, 'next_cursor': following, 'prev_cursor': None}})


def _whole(raw: str) -> int:
    if not raw.isdigit() or len(raw) > 10:
        raise ValueError(raw)
    return int(raw)


# Who reaches it -------------------------------------------------------------------------------------------------------

@bp.route('/api/admin/supported')
@require_oauth('read')
def pixelfed_admin_supported():
    """Whether the token reaches administration at all."""
    return jsonify({'supported': True}) if _held() else _not_found()


# Reports: the admin reports queue ('administer all users') ------------------------------------------------------------

def _queue(status: str = 'open'):
    """The queue's reports the person may see in `status`, of a profile or a status (a community's or a
    conversation's has no Pixelfed form), or None when they administer users nowhere."""
    if 'administer all users' not in _held():
        return None
    reports = shared_admin.reports(g.oauth_user, status)
    return reports.filter(Report.type.in_(PIXELFED_KINDS)) if reports is not None else None


def _kind_of(report: Report) -> str:
    """Pixelfed's report type, from the reasons its report wrote (app.mastodon.pixelfed.REPORT_TYPES), else other."""
    return next((kind for kind, reasons in REPORT_TYPES.items() if reasons == report.reasons), 'other')


def _status(row, viewer: User) -> dict:
    return Page(viewer, [row]).statuses([row])[0]


def mod_report(report: Report) -> dict | None:
    """Pixelfed's mod report, or None for one with nothing its form can show (what it is about gone, or unreadable to
    the person): the account that filed it unless that is hidden here (`shown_reporter`), and the status or the
    profile it is about, the user id beside a local one."""
    viewer = g.oauth_user
    entry = {'id': report.id, 'type': _kind_of(report), 'message': report.description or '',
             'created_at': timestamp(report.created_at)}
    if (reporter := shared_admin.shown_reporter(report)) is not None:
        entry['reported_by_account'] = account(reporter, viewer.id)
    if report.type == REPORT_TYPE_USER:
        person = db.session.get(User, report.suspect_user_id) if report.suspect_user_id else None
        if person is None or person.deleted:
            return None
        entry.update({'object_id': str(person.id), 'object_type': PROFILE_CLASS,
                      'account': account(person, viewer.id)})
        if person.is_local():
            entry['account']['user_id'] = str(person.id)
        return entry
    model, row_id = (PostReply, report.suspect_post_reply_id) if report.type == REPORT_TYPE_REPLY else \
        (Post, report.suspect_post_id)
    row = db.session.get(model, row_id) if row_id else None
    if row is None or not readable(row, viewer.id):
        return None
    entry.update({'object_type': STATUS_CLASS, 'status': _status(row, viewer)})
    entry['object_id'] = entry['status']['id']
    if row.author.is_local():
        entry['status']['user_id'] = str(row.author.id)
    parent = None
    if isinstance(row, PostReply):
        parent = db.session.get(PostReply, row.parent_id) if row.parent_id else db.session.get(Post, row.post_id)
    if parent is not None and readable(parent, viewer.id):
        entry['parent'] = _status(parent, viewer)
    return entry


@bp.route('/api/admin/mod-reports/list')
@require_oauth('read')
def pixelfed_mod_reports():
    """The queue's open reports, newest first, six a page by `page`, as Pixelfed's; one with nothing to show is left
    out of its page, as Pixelfed leaves it out."""
    queue, page = _queue(), _page_number()
    if queue is None:
        return _not_found()
    if page is None:
        return jsonify([])
    rows = queue.order_by(desc(Report.created_at), desc(Report.id)).offset((page - 1) * REPORTS_PAGE) \
        .limit(REPORTS_PAGE).all()
    return jsonify([shown for shown in (mod_report(row) for row in rows) if shown is not None])


@bp.route('/api/admin/mod-reports/handle', methods=['POST'])
@require_oauth('write')
def pixelfed_mod_report_handle():
    """The queue's ignore (app.shared.report.ignore_report) of an open report the person sees. Pixelfed's content
    warning and unlisting have no PieFed form, and any other action is one Pixelfed refuses (403)."""
    if 'administer all users' not in _held(writing=True):
        return _not_found()
    fields = _fields()
    action, raw = fields.get('action'), fields.get('id')
    if not isinstance(action, str) or not action or raw in (None, ''):
        return _refused('The action and id fields are required.')
    if action not in REPORT_ACTIONS:
        return _refused('This action is not allowed', 403)
    report = shared_admin.report_of(g.oauth_user, _whole_or_none(raw), 'open')
    if report is None or report.type not in PIXELFED_KINDS:
        return _not_found()
    if admin_refusal(g.oauth_user, report) is not None:   # oneself, or an account above them (RB6)
        return _refused('This action is not allowed', 403)
    if action == 'ignore':
        ignore_report(report, g.oauth_user)
        return jsonify({'success': True})
    post = db.session.get(Post, report.suspect_post_id) if report.type == REPORT_TYPE_POST else None
    if post is None or post.deleted:
        return _refused(NO_POST_FORM[action])
    refused = _post_refusal(post, MARKS[action])
    if refused is not None:
        return refused
    if action == 'cw':
        apply_post_labels(post, g.oauth_user, True, bool(post.nsfl), bool(post.ai_generated))
    else:
        unlist_post(post, g.oauth_user)
    resolve_report(report, also_resolve_others=False, actor=g.oauth_user, note=REPORT_NOTES[action])
    return jsonify({'success': True})


def _whole_or_none(raw) -> int | None:
    try:
        return _whole(str(raw))
    except ValueError:
        return None


# Autospam: PieFed flags none ------------------------------------------------------------------------------------------

@bp.route('/api/admin/autospam/list')
@require_oauth('read')
def pixelfed_autospam():
    """No post is ever held as autospam here: none to list."""
    return jsonify([]) if 'administer all users' in _held() else _not_found()


@bp.route('/api/admin/autospam/handle', methods=['POST'])
@require_oauth('write')
def pixelfed_autospam_handle():
    """None is held, so whatever is named is none (Pixelfed's findOrFail)."""
    if 'administer all users' not in _held(writing=True):
        return _not_found()
    fields = _fields()
    if fields.get('action') not in AUTOSPAM_ACTIONS or fields.get('id') in (None, ''):
        return _refused('The action and id fields are required.')
    return _not_found()


# Configuration: Pixelfed's config cache, which PieFed has none of ---------------------------------------------------

def _no_config_cache(writing: bool):
    """Pixelfed's configuration screen edits its config cache, which a Pixelfed with it off answers 400; PieFed's
    settings are its admin pages'."""
    if 'change instance settings' not in _held(writing):
        return _not_found()
    return _refused('PieFed is configured on its admin pages', 400)


@bp.route('/api/admin/config')
@require_oauth('read')
def pixelfed_admin_config():
    return _no_config_cache(False)


@bp.route('/api/admin/config/update', methods=['POST'])
@require_oauth('write')
def pixelfed_admin_config_update():
    return _no_config_cache(True)


# Users: the admin users page's local accounts ('administer all users') ---------------------------------------------

def admin_user(person: User) -> dict:
    """Pixelfed's AdminUser. Personal data only as the web's admin pages show it to the person for this account
    (app.shared.admin.shows_email, shows_address): the address, whether it was checked and whether two factors guard
    the account to whoever administers it, the address it signed in from to whoever may see account details;
    otherwise blank. PieFed keeps no time an address was checked, only that it was: the account's creation stands for
    it."""
    actor, held = g.oauth_user, _held()
    administers = shared_admin.shows_email(actor, person, held)
    entity = account(person, actor.id)
    two_factor = administers and db.session.query(UserTotpSecret.id).filter_by(user_id=person.id).first() is not None
    return {
        'id': str(person.id), 'profile_id': str(person.id), 'name': person.title or None,
        'username': person.user_name, 'is_admin': person.is_admin(),
        'email': (person.email or '') if administers else '',
        'email_verified_at': timestamp(person.created) if administers and person.verified else None,
        'two_factor_enabled': two_factor, 'register_source': None,
        'app_register_ip': person.ip_address if shared_admin.shows_address(actor, person, held) else None,
        'has_interstitial': False, 'last_active_at': timestamp(person.last_seen) if person.last_seen else None,
        'created_at': timestamp(person.created), 'avatar': entity['avatar'], 'bio': person.about or '',
        'statuses_count': entity['statuses_count'], 'following_count': entity['following_count'],
        'followers_count': entity['followers_count'], 'is_private': entity['locked'],
    }


def moderation(person: User) -> dict:
    """Pixelfed's limits on an account, as PieFed's states: unlisted is silenced (its posts and comments refused,
    app.shared.account_state), a content warning is sensitized (everything it posts marked sensitive). PieFed strips
    no account's links."""
    return {'unlisted': account_state.is_silenced(person), 'cw': bool(person.sensitized), 'no_autolink': False}


def _local_accounts(writing: bool = False):
    if 'administer all users' not in _held(writing):
        return None
    people = shared_admin.accounts(g.oauth_user)
    return people.filter(User.ap_id.is_(None)) if people is not None else None


@bp.route('/api/admin/users/list')
@require_oauth('read')
def pixelfed_admin_users():
    """The users page's local accounts, by `q` (a part of the name) and `sort`, ten a page by `cursor`."""
    people = _local_accounts()
    if people is None:
        return _not_found()
    sort = request.args.get('sort', 'desc')
    if sort not in ('asc', 'desc'):
        return _refused('The selected sort is invalid.')
    if (q := request.args.get('q', '')):
        people = people.filter(User.user_name.ilike(f'%{q}%'))
    return _cursor_page(people, User.id, asc if sort == 'asc' else desc, USERS_PAGE, '/api/admin/users/list',
                        admin_user, _whole)


def _administered(raw, writing: bool = False) -> User | None:
    """The local account `raw` names if the users page lists it to the person, else None: an id that is no id, held
    by nobody, hidden here, remote or out of their reach, alike (app.shared.admin.account_named)."""
    people = _local_accounts(writing)
    person = shared_admin.account_named(raw) if people is not None else None
    return person if person is not None and people.filter(User.id == person.id).first() is not None else None


@bp.route('/api/admin/users/get')
@require_oauth('read')
def pixelfed_admin_user():
    """One account, with what Pixelfed's moderation screen shows beside it: the reports about it the person's queue
    lists. PieFed keeps no count of its messages sent or of other servers' reports to show."""
    person = _administered(request.args.get('user_id'))
    if person is None:
        return _not_found()
    queue = _queue('any')
    reported = queue.filter(shared_admin.about_account(person.id)).count()
    return jsonify({'data': admin_user(person),
                    'meta': {'cached_at': timestamp(utcnow()), 'account': account(person, g.oauth_user.id),
                             'dms_sent': None, 'report_count': reported, 'remote_report_count': None,
                             'moderation': moderation(person)}})


@bp.route('/api/admin/users/action', methods=['POST'])
@require_oauth('write')
def pixelfed_admin_user_action():
    """`delete` is the users page's delete (never the first account, nor anyone the person may not act on, as the
    page's RB6 rule has it); `unlisted` and `cw` toggle silenced and sensitized, `verify_email` is the edit page's
    "Email address is verified" (not while the account's application waits). Never on an admin, as Pixelfed's.
    PieFed strips no links and keeps its counts as they change: those two are refused."""
    if _local_accounts(writing=True) is None:
        return _not_found()
    fields = _fields()
    action = fields.get('action')
    if action not in USER_ACTIONS or fields.get('id') in (None, ''):
        return _refused('The selected action is invalid.')
    person = _administered(fields.get('id'), writing=True)
    if person is None:
        return _not_found()
    if action in ('no_autolink', 'refresh_stats'):
        return _refused(NO_FORM[action])
    if action == 'delete':
        if not shared_admin.may_delete_account(g.oauth_user, person):
            return _refused(AT_ADMINS, 400)
        delete_user_account(person, g.oauth_user)
        return jsonify({'status': 200, 'msg': 'deleted'})
    if not shared_admin.may_administer(g.oauth_user, person) or person.is_admin():
        return _refused(AT_ADMINS, 400)
    if action == 'verify_email':
        if pending_application(person):   # its application decides first: checked here, it would skip the queue
            return _refused('Its registration application is still waiting for a decision')
        shared_admin.set_verified(person, True)
        db.session.commit()
    else:
        refused = _toggled(person, action, None)
        if refused is not None:
            return refused
    return jsonify({'data': admin_user(person),
                    'meta': {'account': account(person, g.oauth_user.id), 'moderation': moderation(person)}})


def _toggled(person: User, key: str, value: bool | None):
    """`unlisted` (silenced) or `cw` (sensitized) set to `value`, or toggled for None, through the admin's edit page's
    writes (app.shared.account_state); the refusal, if any, as Pixelfed answers one."""
    current = moderation(person)[key]
    change = account_state.set_silenced if key == 'unlisted' else account_state.set_sensitized
    try:
        change(g.oauth_user, person, (not current) if value is None else value)
    except account_state.StateRefused as why:
        return _refused(str(why), 400)
    return None


# Profiles: every account the users page lists, local and remote ('administer all users') -------------------------

def admin_profile(person: User) -> dict:
    """Pixelfed's AdminProfile: the account, its domain, and the limits on it as PieFed's states (`moderation`)."""
    entity = account(person, g.oauth_user.id)
    limits = moderation(person)
    entity.update({'domain': None if person.is_local() else person.ap_domain, 'status': None,
                   'limits': {'exist': limits['unlisted'] or limits['cw'], 'autocw': limits['cw'],
                              'unlisted': limits['unlisted'], 'no_autolink': False, 'banned': False}})
    return entity


def _profiles(writing: bool = False):
    """The accounts the users page lists the person that Pixelfed lists as profiles (none banned, as none suspended
    there), or None when they administer none."""
    if 'administer all users' not in _held(writing):
        return None
    people = shared_admin.accounts(g.oauth_user)
    return people.filter(User.banned.is_(False)) if people is not None else None


@bp.route('/api/admin/profiles/list')
@require_oauth('read')
def pixelfed_admin_profiles():
    """By `q` (the start of the name), `filter` (local or remote) and `sort`, twenty a page by `cursor`. PieFed
    counts no account's followers or posts to sort by apart from the account, so those sorts come in its order."""
    people = _profiles()
    if people is None:
        return _not_found()
    args = request.args
    sort, sort_by, kind = args.get('sort', 'desc'), args.get('sort_by', 'id'), args.get('filter', 'all')
    if sort not in ('asc', 'desc') or sort_by not in PROFILE_SORTS or kind not in ('all', 'local', 'remote') or \
            len(args.get('q', '')) > 120:
        return _refused('The given data was invalid.')
    if (q := args.get('q', '').strip().lstrip('@')):
        people = people.filter(User.user_name.ilike(f'{q}%'))
    if kind != 'all':
        people = people.filter(User.ap_id.is_(None) if kind == 'local' else User.ap_id.isnot(None))
    return _cursor_page(people, User.id, asc if sort == 'asc' else desc, PROFILES_PAGE, '/api/admin/profiles/list',
                        admin_profile, _whole)


@bp.route('/api/admin/profiles/get')
@require_oauth('read')
def pixelfed_admin_profile():
    """One profile, with the reports about it the person's queue lists."""
    people = _profiles()
    person = shared_admin.account_named(request.args.get('id')) if people is not None else None
    if person is None or people.filter(User.id == person.id).first() is None:
        return _not_found()
    about = shared_admin.about_account(person.id)
    return jsonify({'data': admin_profile(person),
                    'meta': {'report_count': _queue('any').filter(about).count(),
                             'open_report_count': _queue().filter(about).count(), 'autospam_count': 0,
                             'is_admin': person.is_admin()}})


@bp.route('/api/admin/profiles/moderate', methods=['POST'])
@require_oauth('write')
def pixelfed_admin_profile_moderate():
    """`unlisted` silences the account and `cw` marks what it posts sensitive (PieFed's states, set to `value`);
    PieFed strips no account's links."""
    if _profiles(writing=True) is None:
        return _not_found()
    fields = _fields()
    key = fields.get('key')
    if key not in ('unlisted', 'cw', 'no_autolink') or fields.get('id') in (None, '') or \
            fields.get('value') in (None, ''):
        return _refused('The given data was invalid.')
    person = shared_admin.account_named(fields.get('id'))
    if person is None or _profiles(writing=True).filter(User.id == person.id).first() is None:
        return _not_found()
    value = _truthy(fields.get('value'))
    if value is None:
        return _refused('The given data was invalid.')
    if key == 'no_autolink':
        return _refused(NO_FORM[key])
    if not shared_admin.may_administer(g.oauth_user, person) or person.is_admin():
        return _refused(AT_ADMINS, 400)
    refused = _toggled(person, key, value)
    return refused if refused is not None else jsonify(admin_profile(person))


# Instances: the instances page ('change instance settings'); a ban is the federation page's blocklist -------------

def _instances(writing: bool = False):
    """The instance rows the instances page lists, none hidden on this storefront, or None when the person may not
    see the page."""
    if 'change instance settings' not in _held(writing) or not shared_admin.may_change_federation(g.oauth_user):
        return None
    return Instance.query.filter(Instance.id.not_in(hidden_instance_ids()))


def _blocked(domain: str) -> bool:
    return shared_admin.instance_blocks().filter(BannedInstances.domain == domain).first() is not None


def admin_instance(row: Instance) -> dict:
    """Pixelfed's AdminInstance: unlisted when the instance edit page silenced it, blocked when the federation page's
    blocklist names it, and the accounts and posts held here from it, counted as read. PieFed keeps no crawl and blocks
    no subdomain with a domain; the note is the instance's edit page's, shown only to whoever may open it ('manage
    remote instances')."""
    notes = row.admin_note if 'manage remote instances' in _held() and \
        user_access('manage remote instances', g.oauth_user.id) else None
    return {'id': row.id, 'domain': row.domain, 'software': row.software, 'unlisted': bool(row.silenced),
            'auto_cw': False, 'banned': _blocked(row.domain),
            'user_count': User.query.filter(User.instance_id == row.id, User.deleted.is_(False)).count(),
            'status_count': row.post_count(), 'last_crawled_at': None,
            'notes': notes, 'base_domain': None, 'ban_subdomains': None, 'actors_last_synced_at': None,
            'created_at': timestamp(row.created_at)}


@bp.route('/api/admin/instances/list')
@require_oauth('write')
def pixelfed_admin_instances():
    """The instances page's rows by `q`, `filter`, `sort` and `sort_by`, ten a page by `cursor` (Pixelfed asks
    `admin:write` of this list). PieFed counts no instance's accounts or posts, so sorted by those, every count is
    alike and the rows come in their order."""
    rows = _instances(writing=True)
    if rows is None:
        return _not_found()
    args = request.args
    sort, sort_by, kind = args.get('sort', 'desc'), args.get('sort_by', 'id'), args.get('filter', 'all')
    if sort not in ('asc', 'desc') or sort_by not in INSTANCE_SORTS or kind not in INSTANCE_FILTERS:
        return _refused('The given data was invalid.')
    if (q := args.get('q', '')):
        rows = rows.filter(Instance.domain.ilike(f'%{q}%'))
    if kind == 'banned':
        rows = rows.filter(Instance.domain.in_(shared_admin.instance_blocks().with_entities(BannedInstances.domain)))
    elif kind == 'unlisted':
        rows = rows.filter(Instance.silenced.is_(True))
    elif kind == 'auto_cw':
        rows = rows.filter(false())
    column, position = (Instance.domain, str) if sort_by == 'domain' else (Instance.id, _whole)
    return _cursor_page(rows, column, asc if sort == 'asc' else desc, INSTANCES_PAGE, '/api/admin/instances/list',
                        admin_instance, position)


def _instance(raw, writing: bool = False) -> Instance | None:
    rows = _instances(writing)
    found = _whole_or_none(raw if raw is not None else '')
    return rows.filter(Instance.id == found).first() if rows is not None and found is not None else None


@bp.route('/api/admin/instances/get')
@require_oauth('read')
def pixelfed_admin_instance():
    row = _instance(request.args.get('id'))
    return jsonify(admin_instance(row)) if row is not None else _not_found()


@bp.route('/api/admin/instances/moderate', methods=['POST'])
@require_oauth('write')
def pixelfed_admin_instance_moderate():
    """`banned` puts the instance on the federation page's blocklist, or takes it off, as the page's save does (its
    modlog entry and its cache); a block a subscription made is the subscription's, not the page's to lift. `unlisted`
    is the instance edit page's silencing (its communities leave All and Popular). PieFed puts no instance's posts
    behind a warning."""
    if _instances(writing=True) is None:
        return _not_found()
    fields = _fields()
    key, raw_value = fields.get('key'), fields.get('value')
    value = _truthy(raw_value) if raw_value not in (None, '') else None
    if key not in INSTANCE_KEYS or fields.get('id') in (None, '') or value is None:
        return _refused('The given data was invalid.')
    row = _instance(fields.get('id'), writing=True)
    if row is None:
        return _not_found()
    if key == 'auto_cw':
        return _refused(NO_FORM[key])
    if key == 'unlisted':   # the instance edit page's silencing, whose page asks 'manage remote instances' (O23)
        if 'manage remote instances' not in _held(writing=True) or \
                not user_access('manage remote instances', g.oauth_user.id):
            return _refused('This action is not allowed', 403)
        shared_admin.silence_instance(g.oauth_user, row, value)
        return jsonify(admin_instance(row))
    if domain_for_host(row.domain) is not None:
        return _refused('A domain of this site cannot be blocked')
    if value and not _blocked(row.domain):
        shared_admin.block_instance(g.oauth_user, row.domain)
    elif not value and _blocked(row.domain):
        shared_admin.unblock_instance(g.oauth_user, row.domain)
    return jsonify(admin_instance(row))


# Stats: the admin home's counts, each as the person may see its page ---------------------------------------------

@bp.route('/api/admin/stats')
@require_oauth('read')
def pixelfed_admin_stats():
    """Pixelfed's admin summary: the open reports and the accounts the person's queue and users page list them, the
    instances page's rows if they may see it (else 0), and this domain's posts as NodeInfo publishes them. PieFed has
    no contact inbox and flags no autospam: none of either."""
    held = _held()
    if not held:
        return _not_found()
    queue, people, instances = _queue(), shared_admin.accounts(g.oauth_user) if 'administer all users' in held \
        else None, _instances()
    here = current_storefront()
    month_ago = utcnow() - timedelta(days=30)
    return jsonify({
        'contact': 0, 'contact_monthly': 0,
        'reports': queue.count() if queue is not None else 0,
        'reports_monthly': _queue('any').filter(Report.created_at > month_ago).count() if queue is not None else 0,
        'statuses': local_posts(federated=here.federates, instance_id=here.instance_id),
        'profiles': people.count() if people is not None else 0,
        'users': people.filter(User.ap_id.is_(None)).count() if people is not None else 0,
        'instances': instances.count() if instances is not None else 0,
        'autospam_count': 0,
    })


@bp.route('/api/admin/instances/refresh-stats', methods=['POST'])
@require_oauth('write')
def pixelfed_admin_instance_refresh():
    """The instance's counts, read afresh: they are counted on every read here, so there is nothing to store."""
    if _instances(writing=True) is None:
        return _not_found()
    raw = _fields().get('id')
    if raw in (None, ''):
        return _refused('The given data was invalid.')
    row = _instance(raw, writing=True)
    return jsonify(admin_instance(row)) if row is not None else _not_found()


def _days(query, column) -> list[dict]:
    """Pixelfed's seven days before today, newest first, each with what `query` holds created on it (by `column`)."""
    today = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    found = []
    for back in range(1, 8):
        start = today - timedelta(days=back)
        found.append({'date': f"{start.strftime('%b')} {start.day} {start.year}", 'label_full': start.strftime('%a'),
                      'label': start.strftime('%a')[0],
                      'count': query.filter(column >= start, column < start + timedelta(days=1)).count()
                      if query is not None else 0})
    return found


def _summary(days: list[dict], total: int) -> dict:
    counts = [day['count'] for day in days]
    return {'days': days, 'total': total, 'min': min(counts), 'max': max(counts), 'change': sum(counts)}


@bp.route('/api/admin/instance/stats')
@require_oauth('read')
def pixelfed_admin_instance_stats():
    """Pixelfed's graphs of the week before today: the local accounts the users page lists the person, the posts the
    content page could list them made here, and the instances the instances page lists, each 0 where they may not see
    that page; counted on every read (`refresh` changes nothing)."""
    held = _held()
    if not held:
        return _not_found()
    people = shared_admin.accounts(g.oauth_user) if 'administer all users' in held else None
    people = people.filter(User.ap_id.is_(None)) if people is not None else None
    posts = shared_admin.content_posts(g.oauth_user) if 'administer communities pages' in held else None
    posts = posts.filter(Post.instance_id.in_(hosted_instance_ids())) if posts is not None else None
    instances = _instances()
    return jsonify({
        'cached_at': timestamp(utcnow()),
        'users': _summary(_days(people, User.created), people.count() if people is not None else 0),
        'posts': _summary(_days(posts, Post.posted_at), posts.count() if posts is not None else 0),
        'instances': _summary(_days(instances, Instance.created_at), instances.count() if instances is not None else 0),
    })


# Posts: what the content page could list ('administer communities pages'); a post's moderation as the web's ------

POSTS_PAGE = 30   # Pixelfed's
POST_FILTERS = ('all', 'local', 'remote', 'nsfw', 'unlisted', 'private')


def _content_posts(writing: bool = False):
    if 'administer communities pages' not in _held(writing):
        return None
    return shared_admin.content_posts(g.oauth_user)


def _statuses(rows: list) -> list[dict]:
    """The statuses of `rows` the person may read, as one Mastodon page shows them."""
    rows = [row for row in rows if readable(row, g.oauth_user.id)]
    return Page(g.oauth_user, rows).statuses(rows) if rows else []


@bp.route('/api/admin/posts/list')
@require_oauth('read')
def pixelfed_admin_posts():
    """By `q` (a status id, `@name` for an account's, else words of the title or text), `filter`, `profile_id` and
    `sort`, thirty a page by `cursor` (a position). Only posts open to anyone are listed, as the content page lists
    them, so `private` (followers-only) lists none."""
    posts = _content_posts()
    if posts is None:
        return _not_found()
    args = request.args
    q, kind, sort = args.get('q', '').strip(), args.get('filter', 'local'), args.get('sort', 'desc')
    if kind not in POST_FILTERS or sort not in ('asc', 'desc') or len(q) > 120:
        return _refused('The given data was invalid.')
    if (profile := args.get('profile_id', '')):
        posts = posts.filter(Post.user_id == _whole_or_none(profile) if _whole_or_none(profile) else false())
    local = Post.instance_id.in_(hosted_instance_ids())
    posts = posts.filter({'all': true(), 'local': local, 'remote': ~local, 'nsfw': Post.nsfw.is_(True),
                          'unlisted': Post.visibility == VISIBILITY_UNLISTED, 'private': false()}[kind])
    if q.isdigit():
        found = find_status(q)
        posts = posts.filter(Post.id == found.id if isinstance(found, Post) else false())
    elif q.startswith('@'):
        author = User.query.filter(local_clause(User, q[1:])).first() if q[1:] else None
        posts = posts.filter(Post.user_id == author.id if author is not None else false())
    elif q:
        posts = posts.filter(or_(Post.title.ilike(like_pattern(q), escape='\\'),
                                 Post.body.ilike(like_pattern(q), escape='\\')))
    order = asc if sort == 'asc' else desc
    raw = args.get('cursor', '')
    after = _whole_or_none(raw) if raw and len(raw) <= 12 else None
    if raw and after is None:
        return _refused('cursor is not a position', 400)
    if after is not None:
        posts = posts.filter(Post.id > after if order is asc else Post.id < after)
    rows = posts.order_by(order(Post.id)).limit(POSTS_PAGE + 1).all()
    shown, more = rows[:POSTS_PAGE], len(rows) > POSTS_PAGE
    base = domain_base_url(current_storefront()) + '/api/admin/posts/list'
    return jsonify({'data': _statuses(shown),
                    'meta': {'path': base, 'per_page': POSTS_PAGE,
                             'next_cursor': str(shown[-1].id) if more else None, 'prev_cursor': None}})


def _listed_post(raw, writing: bool = False) -> Post | None:
    """The post the status id `raw` names if the content page could list it to the person: an id that is no id, a
    comment, one held by nobody, deleted, hidden here or out of their reach, alike."""
    posts = _content_posts(writing)
    found = find_status(str(raw)) if posts is not None and raw not in (None, '') else None
    if not isinstance(found, Post) or posts.filter(Post.id == found.id).first() is None:
        return None
    return found if readable(found, g.oauth_user.id) else None


@bp.route('/api/admin/posts/get')
@require_oauth('read')
def pixelfed_admin_post():
    """One post, with the reports the person's queue lists about it and its author's limits."""
    post = _listed_post(request.args.get('id'))
    if post is None:
        return _not_found()
    queue = _queue('any')
    about = Report.suspect_post_id == post.id
    author = post.author
    return jsonify({'data': _statuses([post])[0], 'meta': {
        'is_local': post.is_local(), 'type': 'photo' if post.image_id else 'text',
        'scope': 'public' if post.visibility == VISIBILITY_PUBLIC else 'unlisted',
        'is_nsfw': bool(post.nsfw),
        'report_count': queue.filter(about).count() if queue is not None else 0,
        'open_report_count': _queue().filter(about).count() if queue is not None else 0, 'autospam': False,
        'profile': {'id': str(author.id), 'username': author.user_name, 'is_local': author.is_local(),
                    'user_id': str(author.id) if author.is_local() else None,
                    'is_admin': author.is_local() and author.is_admin(), 'moderation': moderation(author)}}})


@bp.route('/api/admin/moderate/post/<status_id>', methods=['POST'])
@require_oauth('write')
def pixelfed_admin_moderate_post(status_id):
    """Pixelfed's post moderation (answered 403 to anyone who may not, as Pixelfed's): `delete` is the moderators'
    removal (app.shared.post.mod_remove_post, kept as evidence), `cw` toggles the post's sensitive label as the label
    form does, `mark-unlisted` unlists a public post, and `mark-spammer` silences its author and marks what they post
    sensitive (reversible, on the admin's edit page). Nothing widens who may see a post (`mark-public`), and a
    moderator does not make a post followers-only here (`mark-private`)."""
    held = _held(writing=True)
    if not held:
        return _refused('This action is not allowed', 403)
    action = _fields().get('action')
    if action not in POST_ACTIONS:
        return _refused('The selected action is invalid.')
    if action == 'mark-public':
        return _refused(WIDER, 403)
    if action == 'mark-private':
        return _refused(PRIVATE, 403)
    if MARKS[action] not in held or (action == 'mark-spammer' and 'administer all users' not in held):
        return _refused('This action is not allowed', 403)
    post = _listed_post(status_id, writing=True)
    if post is None:
        return _refused('Cannot find status', 400)
    if action == 'mark-spammer':
        person = post.author
        profiles = _profiles(writing=True)
        if profiles is None or profiles.filter(User.id == person.id).first() is None:
            return _refused('This action is not allowed', 403)
        if not shared_admin.may_administer(g.oauth_user, person) or person.is_admin():
            return _refused(AT_ADMINS, 400)
        for key in ('unlisted', 'cw'):
            refused = _toggled(person, key, True)
            if refused is not None:
                return refused
        return jsonify(_statuses([post])[0])
    refused = _post_refusal(post, MARKS[action])
    if refused is not None:
        return refused
    if action == 'delete':
        mod_remove_post(post.id, 'Removed by an admin', SRC_API, Authorised(g.oauth_user))
        return jsonify([])
    if action == 'cw':
        apply_post_labels(post, g.oauth_user, not post.nsfw, bool(post.nsfl), bool(post.ai_generated))
    else:
        unlist_post(post, g.oauth_user)
    return jsonify(_statuses([post])[0])
