"""A moderator's and an admin's part of Lemmy's API: the report counts Jerboa asks for on every start, the report
queues, removing, locking and featuring, the vote lists, bans and the modlog. Each goes through alpha's handler, so
app/shared's checks, modlog and federation, and alpha's permission test for the same request (a community's moderators,
or a holder of the role that reaches it)."""
from datetime import datetime, timezone

from flask import jsonify
from marshmallow import EXCLUDE
from sqlalchemy import func

from app.api.alpha.schema import CommunityModerationBanRequest, CommunityModerationUnbanRequest, FeaturePostRequest, GetCommentReportListRequest, GetModLogRequest, \
    GetPostReportListRequest, GetPrivateMessageReportListRequest, ListPostLikesRequest, LockPostRequest, \
    PutCommentReportResolveRequest, PutPostReportResolveRequest, PutPrivateMessageReportResolveRequest, \
    RemoveCommentRequest, RemovePostRequest, UserBanRequest, UserUnbanRequest
from app.api.alpha.utils.community import post_community_moderate_ban, put_community_moderate_unban
from app.api.alpha.utils.misc import get_modlog
from app.api.alpha.utils.post import get_post_like_list, get_post_report_list, post_post_feature, post_post_lock, \
    post_post_remove, put_post_report_resolve
from app.api.alpha.utils.private_message import get_private_message_report_list, put_private_message_report_resolve
from app.api.alpha.utils.reply import get_reply_report_list, post_reply_remove, put_reply_report_resolve
from app.api.alpha.utils.user import post_user_ban, post_user_unban
from app.api.alpha.views import user_view
from app.constants import REPORT_STATE_RESOLVED
from app.lemmy import arguments, bp, shapes
from app.local_only import without_hidden_reports, without_local_only_actors
from app.models import Report, User
from app.permissions import domain_clause, domains_for
from app.utils import authorise_api_user, reachable_community_ids, user_access

REPORT_LISTED = ('community_id', 'post_id', 'comment_id', 'private_message_id', 'unresolved_only', 'page', 'limit')
MODLOG_LISTED = ('mod_person_id', 'community_id', 'page', 'limit', 'type_', 'other_person_id', 'post_id', 'comment_id')
BANNED_LISTED = 500


def _reports(user, community_id: int | None, unresolved_only: bool = True):
    """The reports `user` deals with (alpha's report lists' rule), in `community_id` if given, the unresolved only
    unless asked for every one. Lemmy 1.0's report list (app.lemmy.v4.moderation) reads them too."""
    reports = Report.query.filter(Report.status < REPORT_STATE_RESOLVED) if unresolved_only else Report.query
    reachable = reachable_community_ids('moderate all communities', user.id)
    if reachable is not None:
        reports = reports.filter(Report.in_community_id.in_(sorted(reachable)))
    if community_id is not None:
        reports = reports.filter(Report.in_community_id == community_id)
    return without_hidden_reports(reports)


def report_counts(user, community_id: int | None) -> tuple[int, int, int]:
    """What the person's report queues hold, unresolved, in `community_id` if given: posts, comments and messages,
    which are nothing for one who moderates nothing. Messages are reported to those who administer users."""
    reports = _reports(user, community_id)
    post_reports = reports.filter(Report.suspect_post_id.isnot(None), Report.suspect_post_reply_id.is_(None)).count()
    comment_reports = reports.filter(Report.suspect_post_reply_id.isnot(None)).count()
    messages = 0
    if community_id is None and user_access('administer all users', user.id):
        messages = without_hidden_reports(Report.query.filter(Report.status < REPORT_STATE_RESOLVED,
                                                              Report.targets.op('->')('suspect_message_id').isnot(None)))\
            .count()
    return post_reports, comment_reports, messages


@bp.route('/api/v3/user/report_count')
def report_count():
    """The badge on Jerboa's menu."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    community_id = arguments.query(('community_id',)).get('community_id')
    community_id = int(community_id) if str(community_id).isdigit() else None
    post_reports, comment_reports, messages = report_counts(user, community_id)
    return jsonify(community_id=community_id, comment_reports=comment_reports, post_reports=post_reports,
                   private_message_reports=messages)


def _post_response(alpha: dict):
    """PostResponse, from alpha's."""
    return jsonify(post_view=shapes.post_view(alpha['post_view']))


@bp.route('/api/v3/post/remove', methods=['POST'])
def remove_post():
    """A moderator removes a post, or restores it."""
    return _post_response(post_post_remove(arguments.auth(), arguments.body(RemovePostRequest)))


@bp.route('/api/v3/post/lock', methods=['POST'])
def lock_post():
    """A moderator locks a post, or unlocks it."""
    return _post_response(post_post_lock(arguments.auth(), arguments.body(LockPostRequest)))


@bp.route('/api/v3/post/feature', methods=['POST'])
def feature_post():
    """Pins a post to its community or to the site, or unpins it."""
    return _post_response(post_post_feature(arguments.auth(), arguments.body(FeaturePostRequest)))


@bp.route('/api/v3/comment/remove', methods=['POST'])
def remove_comment():
    """A moderator removes a comment, or restores it."""
    alpha = post_reply_remove(arguments.auth(), arguments.body(RemoveCommentRequest))
    return jsonify(comment_view=shapes.comment_view(alpha['comment_view']), recipient_ids=[])


@bp.route('/api/v3/post/report/list')
def post_reports():
    """The reports of posts the person deals with."""
    data = GetPostReportListRequest().load(arguments.query(REPORT_LISTED), unknown=EXCLUDE)
    alpha = get_post_report_list(arguments.auth(), data)
    return jsonify(post_reports=[shapes.post_report_view(view) for view in alpha['post_reports']])


@bp.route('/api/v3/post/report/resolve', methods=['PUT'])
def resolve_post_report():
    """Resolves a report of a post, or reopens it."""
    alpha = put_post_report_resolve(arguments.auth(), arguments.body(PutPostReportResolveRequest))
    return jsonify(post_report_view=shapes.post_report_view(alpha['post_report_view']))


@bp.route('/api/v3/comment/report/list')
def comment_reports():
    """The reports of comments the person deals with."""
    data = GetCommentReportListRequest().load(arguments.query(REPORT_LISTED), unknown=EXCLUDE)
    alpha = get_reply_report_list(arguments.auth(), data)
    return jsonify(comment_reports=[shapes.comment_report_view(view) for view in alpha['comment_reports']])


@bp.route('/api/v3/comment/report/resolve', methods=['PUT'])
def resolve_comment_report():
    """Resolves a report of a comment, or reopens it."""
    alpha = put_reply_report_resolve(arguments.auth(), arguments.body(PutCommentReportResolveRequest))
    return jsonify(comment_report_view=shapes.comment_report_view(alpha['comment_report_view']))


@bp.route('/api/v3/private_message/report/list')
def private_message_reports():
    """The reports of private messages, for those who administer users."""
    data = GetPrivateMessageReportListRequest().load(arguments.query(REPORT_LISTED), unknown=EXCLUDE)
    alpha = get_private_message_report_list(arguments.auth(), data)
    return jsonify(private_message_reports=[shapes.private_message_report_view(view)
                                            for view in alpha['private_message_reports']])


@bp.route('/api/v3/private_message/report/resolve', methods=['PUT'])
def resolve_private_message_report():
    """Resolves a report of a private message, or reopens it."""
    alpha = put_private_message_report_resolve(arguments.auth(), arguments.body(PutPrivateMessageReportResolveRequest))
    return jsonify(private_message_report_view=shapes.private_message_report_view(alpha['private_message_report_view']))


@bp.route('/api/v3/post/like/list')
def post_votes():
    """Who voted on a post, for those alpha lets see it."""
    data = ListPostLikesRequest().load(arguments.query(('post_id', 'page', 'limit')), unknown=EXCLUDE)
    alpha = get_post_like_list(arguments.auth(), data)
    return jsonify(post_likes=[shapes.vote_view(vote) for vote in alpha['post_likes']])


def _expiry(given) -> str | None:
    """Lemmy's `expires`, a Unix time in seconds, as the ISO time alpha's ban takes; None for none given."""
    if given is None:
        return None
    if not isinstance(given, int) or isinstance(given, bool):
        raise Exception('invalid_unix_time')
    try:
        return datetime.fromtimestamp(given, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')
    except (OverflowError, OSError, ValueError):
        raise Exception('invalid_unix_time')


def _person_view(person_id: int, viewer_id: int) -> dict:
    """PersonView of an account as the viewer sees it, for an answer whose alpha handler returns none."""
    return shapes.person_view(user_view(user=person_id, variant=2, user_id=viewer_id))


def community_ban(fields: dict, expires_key: str, remove_key: str) -> tuple[int, int]:
    """BanFromCommunity through alpha's community ban and unban, its expiry (Unix seconds) and its removal of the
    person's content under each version's names: (the person, the viewer). Lemmy's ban without an expiry is for good.
    PieFed's ban leaves the person's posts and comments where they are, so a removal is refused rather than ignored."""
    if not isinstance(fields.get('ban'), bool):
        raise Exception('invalid_request')
    if fields.get(remove_key) is True:
        raise Exception('not_supported')
    body = {'community_id': fields.get('community_id'), 'user_id': fields.get('person_id')}
    if fields['ban']:
        expires = _expiry(fields.get(expires_key))
        body['reason'] = fields.get('reason') or ''
        body.update({'expires_at': expires} if expires else {'permanent': True})
        data = CommunityModerationBanRequest().load(body, unknown=EXCLUDE)
        post_community_moderate_ban(arguments.auth(), data)
    else:
        data = CommunityModerationUnbanRequest().load(body, unknown=EXCLUDE)
        put_community_moderate_unban(arguments.auth(), data)
    return data['user_id'], authorise_api_user(arguments.auth())


@bp.route('/api/v3/community/ban_user', methods=['POST'])
def ban_from_community():
    """Bans a person from a community, or unbans them."""
    fields = arguments.fields()
    person_id, viewer = community_ban(fields, 'expires', 'remove_data')
    return jsonify(person_view=_person_view(person_id, viewer), banned=fields['ban'])


def site_ban(fields: dict, expires_key: str, remove_key: str) -> dict:
    """BanPerson through alpha's site ban and unban (who may ban whom is alpha's, as the web's), under each version's
    names: alpha's answer. PieFed's site ban has no end, so one with an expiry is refused rather than made for good;
    a removal of the person's content is alpha's purge of it."""
    if not isinstance(fields.get('ban'), bool):
        raise Exception('invalid_request')
    if fields['ban']:
        if fields.get(expires_key) is not None:
            raise Exception('not_supported')
        data = UserBanRequest().load({'person_id': fields.get('person_id'), 'ban_ip_address': False,
                                      'purge_content': fields.get(remove_key) is True,
                                      'reason': fields.get('reason') or ''}, unknown=EXCLUDE)
        return post_user_ban(arguments.auth(), data)
    return post_user_unban(arguments.auth(), UserUnbanRequest().load({'person_id': fields.get('person_id')},
                                                                     unknown=EXCLUDE))


@bp.route('/api/v3/user/ban', methods=['POST'])
def ban_person():
    """Bans a person from the site, or unbans them."""
    fields = arguments.fields()
    alpha = site_ban(fields, 'expires', 'remove_data')
    return jsonify(person_view=shapes.person_view(alpha['person_view']), banned=fields['ban'])


@bp.route('/api/v3/user/banned')
def banned_people():
    """BannedPersonsResponse: the banned accounts the admin users page shows this person ('administer all users', on
    the domains they hold it on), none hidden here; the newest bans first."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    domains = domains_for('administer all users', user.id)
    if domains is not None and not domains:
        raise Exception('not_an_admin')
    banned = without_local_only_actors(User.query.filter(User.banned.is_(True), User.deleted.is_(False))
                                       .filter(domain_clause(User.site_domain_id, domains)), User)
    banned = banned.order_by(func.coalesce(User.last_seen, User.created).desc()).limit(BANNED_LISTED)
    return jsonify(banned=[_person_view(person.id, user.id) for person in banned])


@bp.route('/api/v3/modlog')
def modlog():
    """GetModlogResponse over alpha's modlog, which shows each reader what the web modlog shows them."""
    raw = arguments.query(MODLOG_LISTED)
    data = GetModLogRequest().load(raw, unknown=EXCLUDE)
    return jsonify(shapes.modlog(get_modlog(arguments.auth(), data)))

