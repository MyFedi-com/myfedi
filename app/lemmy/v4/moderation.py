"""A moderator's and an admin's part of Lemmy 1.0's API: the reports, removing, locking and featuring, the vote lists,
bans, warnings and the modlog, over v3's code (app.lemmy.moderation), alpha's handlers and, for a warning,
app.shared.account_state. Lemmy 1.0 lists every kind of report in one queue (newest first unless asked for the oldest)
and every kind of modlog entry in one log, newest first: both are put together here."""
from datetime import datetime

from flask import g, request
from marshmallow import EXCLUDE
from sqlalchemy import and_, or_

from app.extensions import db
from app.admin.scope import Scope
from app.api.alpha.schema import FeaturePostRequest, ListCommentLikesRequest, ListPostLikesRequest, \
    LockPostRequest, PutCommentReportResolveRequest, PutPostReportResolveRequest, \
    PutPrivateMessageReportResolveRequest, RemoveCommentRequest, RemovePostRequest, ReportCommentRequest, \
    ReportPostRequest
from app.api.alpha.utils.misc import get_modlog
from app.api.alpha.utils.post import get_post_like_list, post_post_feature, post_post_lock, post_post_remove, \
    post_post_report, put_post_report_resolve
from app.api.alpha.utils.private_message import put_private_message_report_resolve
from app.api.alpha.utils.reply import get_reply, get_reply_like_list, post_reply_remove, post_reply_report, \
    put_reply_report_resolve
from app.constants import REPORT_STATE_RESOLVED, REPORT_TYPE_COMMUNITY
from app.api.alpha.views import post_report_view as alpha_post_report_view, private_message_view, \
    post_view, reply_report_view as alpha_reply_report_view, reply_view, user_view
from app.lemmy import arguments
from app.lemmy import moderation as v3
from app.lemmy import shapes as v3_shapes
from app.lemmy.v4 import bp, paging, shapes
from app.lemmy.v4.communities import community_report_view
from app.lemmy.v4.answers import answer
from app.local_only import prime_reporters, without_hidden_reports
from app.mastodon.readable import readable
from app.models import ChatMessage, Post, PostReply, Report
from app.shared import account_state
import app.shared.admin as shared_admin
from app.permissions import domains_for
from app.utils import authorise_api_user, user_access

FEATURE_TYPES = {'community': 'Community', 'local': 'Local'}
REPORT_KINDS = {'all': ('post', 'comment', 'private_message', 'community'), 'posts': ('post',),
                'comments': ('comment',), 'private_messages': ('private_message',), 'communities': ('community',)}
DEFAULT_LIMIT = 20
REPORT_CLAUSES = {'post': lambda: and_(Report.suspect_post_id.isnot(None), Report.suspect_post_reply_id.is_(None)),
                  'comment': lambda: Report.suspect_post_reply_id.isnot(None),
                  'private_message': lambda: Report.targets.op('->')('suspect_message_id').isnot(None),
                  'community': lambda: Report.type == REPORT_TYPE_COMMUNITY}
# By v3's list name: Lemmy 1.0's kind, the entry's key, its flag, whether the flag itself says the action was undone
# (else its negation does), and the targets. An entry whose target is gone is left out, as an app fails the whole list
# on one bad entry
MODLOG = {'removed_posts': ('mod_remove_post', 'mod_remove_post', 'removed', False,
                            {'post': 'target_post', 'community': 'target_community'}),
          'locked_posts': ('mod_lock_post', 'mod_lock_post', 'locked', False,
                           {'post': 'target_post', 'community': 'target_community'}),
          'featured_posts': ('mod_feature_post_community', 'mod_feature_post', 'featured', False,
                             {'post': 'target_post', 'community': 'target_community'}),
          'removed_comments': ('mod_remove_comment', 'mod_remove_comment', 'removed', False,
                               {'comment': 'target_comment', 'commenter': 'target_person', 'post': 'target_post',
                                'community': 'target_community'}),
          'removed_communities': ('admin_remove_community', 'mod_remove_community', 'removed', False,
                                  {'community': 'target_community'}),
          'banned_from_community': ('mod_ban_from_community', 'mod_ban_from_community', 'banned', False,
                                    {'community': 'target_community', 'banned_person': 'target_person'}),
          'banned': ('admin_ban', 'mod_ban', 'banned', False, {'banned_person': 'target_person'}),
          'added_to_community': ('mod_add_to_community', 'mod_add_community', 'removed', True,
                                 {'community': 'target_community', 'modded_person': 'target_person'}),
          'added': ('admin_add', 'mod_add', 'removed', True, {'modded_person': 'target_person'})}
MODLOG_TYPES = {'all': 'All', **{kind: alpha for alpha, (kind, *_rest) in zip(
    ('ModRemovePost', 'ModLockPost', 'ModFeaturePost', 'ModRemoveComment', 'ModRemoveCommunity',
     'ModBanFromCommunity', 'ModBan', 'ModAddCommunity', 'ModAdd'), MODLOG.values())}}
UNLOGGED = ('admin_allow_instance', 'admin_block_instance', 'admin_purge_comment', 'admin_purge_community',
            'admin_purge_person', 'admin_purge_post', 'admin_feature_post_site', 'mod_change_community_visibility',
            'mod_transfer_community', 'mod_lock_comment', 'mod_warn_comment', 'mod_warn_post')
MODLOG_FILTERS = ('mod_person_id', 'community_id', 'other_person_id', 'post_id', 'comment_id')


def private_message_report_view(alpha: dict) -> dict:
    """PrivateMessageReportView, from alpha's (views.private_message_view variant 3) as v3 makes it: the reporter is
    `creator`, a neutral person when hidden here."""
    lemmy = v3_shapes.private_message_report_view(alpha)
    report = lemmy['private_message_report']
    creator = alpha['creator']
    return {'private_message_report': {'id': report['id'], 'creator_id': report['creator_id'],
                                       'private_message_id': report['private_message_id'],
                                       'original_pm_text': report['original_pm_text'], 'reason': report['reason'],
                                       'resolved': report['resolved'], 'published_at': report['published']},
            'private_message': shapes.private_message(alpha['private_message']),
            'creator': shapes.person(creator), 'private_message_creator': shapes.person(alpha['private_message_creator']),
            'creator_is_admin': creator['id'] in g.admin_ids, 'creator_banned': bool(creator['banned'])}


def post_report_view(alpha: dict) -> dict:
    """PostReportView, from alpha's (views.post_report_view): the reported post's view, its creator's flags, and the
    reporter as `creator`."""
    report = v3_shapes.post_report_view(alpha)['post_report']
    view = shapes.post_view({**alpha, 'creator': alpha['post_creator']})
    return {'post_report': {'id': report['id'], 'creator_id': report['creator_id'], 'post_id': report['post_id'],
                            'original_post_name': report['original_post_name'],
                            'original_post_body': report['original_post_body'], 'reason': report['reason'],
                            'resolved': report['resolved'], 'published_at': report['published'],
                            'violates_instance_rules': False},
            'post': view['post'], 'community': view['community'], 'creator': shapes.person(alpha['creator']),
            'post_creator': view['creator'], 'community_actions': view['community_actions'],
            'post_actions': view['post_actions'], 'creator_is_admin': view['creator_is_admin'],
            'creator_is_moderator': view['creator_is_moderator'], 'creator_banned': view['creator_banned'],
            'creator_banned_from_community': view['creator_banned_from_community'], 'tags': view['tags']}


def comment_report_view(alpha: dict) -> dict:
    """CommentReportView, from alpha's (views.reply_report_view): the reported comment's view, its creator's flags,
    and the reporter as `creator`."""
    report = v3_shapes.comment_report_view(alpha)['comment_report']
    view = shapes.comment_view({**alpha, 'creator': alpha['comment_creator']})
    return {'comment_report': {'id': report['id'], 'creator_id': report['creator_id'],
                               'comment_id': report['comment_id'],
                               'original_comment_text': report['original_comment_text'], 'reason': report['reason'],
                               'resolved': report['resolved'], 'published_at': report['published'],
                               'violates_instance_rules': False},
            'comment': view['comment'], 'post': view['post'], 'community': view['community'],
            'creator': shapes.person(alpha['creator']), 'comment_creator': view['creator'],
            'comment_actions': view['comment_actions'], 'community_actions': view['community_actions'],
            'creator_is_admin': view['creator_is_admin'], 'creator_is_moderator': view['creator_is_moderator'],
            'creator_banned': view['creator_banned'],
            'creator_banned_from_community': view['creator_banned_from_community'], 'tags': view['tags']}


def _post_response(alpha: dict):
    """PostResponse, from alpha's."""
    return answer({'post_view': shapes.post_view(alpha['post_view'])})


def _comment_response(alpha: dict):
    """CommentResponse, from alpha's."""
    return answer({'comment_view': shapes.comment_view(alpha['comment_view'])})


def _no_children(fields: dict) -> None:
    """Lemmy 1.0 removes a post's or comment's replies with it when asked; PieFed's removal does not, so that is
    refused rather than ignored."""
    if fields.get('remove_children') is True:
        raise Exception('not_supported')


@bp.route('/post/remove', methods=['POST'])
def remove_post():
    """A moderator removes a post, or restores it."""
    _no_children(arguments.fields())
    return _post_response(post_post_remove(arguments.auth(), arguments.body(RemovePostRequest)))


@bp.route('/post/lock', methods=['POST'])
def lock_post():
    """A post locked or unlocked by alpha's handler. PieFed's lock records no reason (as v3's)."""
    return _post_response(post_post_lock(arguments.auth(), arguments.body(LockPostRequest)))


@bp.route('/post/feature', methods=['POST'])
def feature_post():
    """Featured in its community (its moderators) or on the site (who may feature instance-wide), alpha's."""
    fields = arguments.fields()
    feature_type = FEATURE_TYPES.get(fields.get('feature_type'))
    if feature_type is None:
        raise Exception('invalid_request')
    data = FeaturePostRequest().load({'post_id': fields.get('post_id'), 'featured': fields.get('featured'),
                                      'feature_type': feature_type}, unknown=EXCLUDE)
    return _post_response(post_post_feature(arguments.auth(), data))


@bp.route('/comment/remove', methods=['POST'])
def remove_comment():
    """A moderator removes a comment, or restores it."""
    _no_children(arguments.fields())
    return _comment_response(post_reply_remove(arguments.auth(), arguments.body(RemoveCommentRequest)))


def _not_for_the_instance(fields: dict) -> None:
    """Lemmy 1.0 sends a report that breaks the instance's rules to its admins instead of the community's moderators.
    PieFed's report goes to the community's moderators, and its admins see every queue, so a report asked to go to
    the admins alone is refused rather than sent elsewhere."""
    if fields.get('violates_instance_rules') is True:
        raise Exception('not_supported')


@bp.route('/post/report', methods=['POST'])
def report_post():
    """Reports a post to its community's moderators."""
    _not_for_the_instance(arguments.fields())
    alpha = post_post_report(arguments.auth(), arguments.body(ReportPostRequest))
    return answer({'post_report_view': post_report_view(alpha['post_report_view'])})


@bp.route('/comment/report', methods=['POST'])
def report_comment():
    """Reports a comment to its community's moderators."""
    _not_for_the_instance(arguments.fields())
    alpha = post_reply_report(arguments.auth(), arguments.body(ReportCommentRequest))
    return answer({'comment_report_view': comment_report_view(alpha['comment_report_view'])})


def _no_conclusion(fields: dict) -> None:
    """Lemmy 1.0 keeps a moderator's conclusion with a resolved report; PieFed keeps none, so one is refused rather
    than dropped."""
    if fields.get('conclusion'):
        raise Exception('not_supported')


@bp.route('/post/report/resolve', methods=['PUT'])
def resolve_post_report():
    """Resolves a report of a post, or reopens it."""
    _no_conclusion(arguments.fields())
    alpha = put_post_report_resolve(arguments.auth(), arguments.body(PutPostReportResolveRequest))
    return answer({'post_report_view': post_report_view(alpha['post_report_view'])})


@bp.route('/comment/report/resolve', methods=['PUT'])
def resolve_comment_report():
    """Resolves a report of a comment, or reopens it."""
    _no_conclusion(arguments.fields())
    alpha = put_reply_report_resolve(arguments.auth(), arguments.body(PutCommentReportResolveRequest))
    return answer({'comment_report_view': comment_report_view(alpha['comment_report_view'])})


@bp.route('/private_message/report/resolve', methods=['PUT'])
def resolve_private_message_report():
    """Resolves a report of a private message, or reopens it."""
    _no_conclusion(arguments.fields())
    alpha = put_private_message_report_resolve(arguments.auth(), arguments.body(PutPrivateMessageReportResolveRequest))
    return answer({'private_message_report_view': private_message_report_view(alpha['private_message_report_view'])})


def _warned(model, field: str):
    """The signed-in person and the post or comment `field` names, readable to them, with the warning's words; or the
    refusal. A warning is PieFed's account warning (app.shared.account_state.warn): told to the author, kept on their
    warnings page, given by who administers the author's account as the users page lets them. One nobody can be given
    (to oneself, the first account or a remote author, whom no warning reaches) is not_supported. A community's
    moderator who is not that has none to give."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    fields = arguments.fields()
    target_id, reason = fields.get(field), fields.get('reason')
    if type(target_id) is not int or not isinstance(reason, str) or not reason.strip():
        raise Exception('invalid_request')
    row = db.session.get(model, target_id)
    if not readable(row, user.id, moderating=True):
        raise Exception('not_found')
    if not shared_admin.may_administer(user, row.author):
        raise Exception('not_an_admin')
    try:
        account_state.warn(user, row.author, 'none', reason)
    except account_state.StateRefused:
        raise Exception('not_supported') from None
    return user, row


@bp.route('/post/warn', methods=['POST'])
def warn_post():
    """Warns a post's author."""
    user, post = _warned(Post, 'post_id')
    return answer({'post_view': shapes.post_view(post_view(post=post, variant=2, user_id=user.id))})


@bp.route('/comment/warn', methods=['POST'])
def warn_comment():
    """Warns a comment's author."""
    _user, reply = _warned(PostReply, 'comment_id')
    return answer({'comment_view': shapes.comment_view(get_reply(arguments.auth(), {'id': reply.id})['comment_view'])})


def _votes(listed, schema, key: str, target: str):
    """PagedResponse<VoteView>: alpha's vote list for its community's moderators (alpha's check)."""
    query = {target: request.args.get(target, ''), **paging.arguments()}
    data = schema().load({name: value for name, value in query.items() if value != ''}, unknown=EXCLUDE)
    alpha = listed(arguments.auth(), data)
    return answer(paging.paged([shapes.vote_view(vote) for vote in alpha[key]], alpha['next_page'] is not None))


@bp.route('/post/like/list')
def post_votes():
    """Who voted on a post."""
    return _votes(get_post_like_list, ListPostLikesRequest, 'post_likes', 'post_id')


@bp.route('/comment/like/list')
def comment_votes():
    """Who voted on a comment."""
    return _votes(get_reply_like_list, ListCommentLikesRequest, 'comment_likes', 'comment_id')


def _report_kind(report) -> str:
    """Which of REPORT_KINDS a report is. A report of a comment also names its post, so the comment is asked first."""
    if report.type == REPORT_TYPE_COMMUNITY:
        return 'community'
    if report.suspect_post_reply_id is not None:
        return 'comment'
    return 'post' if report.suspect_post_id is not None else 'private_message'


def _report_view(report, user_id: int) -> dict:
    """ReportCombinedView of one report, of whatever kind."""
    kind = _report_kind(report)
    if kind == 'post':
        view = post_report_view(alpha_post_report_view(report, report.suspect_post_id, user_id, variant=2))
    elif kind == 'comment':
        view = comment_report_view(alpha_reply_report_view(report, report.suspect_post_reply_id, user_id, variant=2))
    elif kind == 'community':
        view = community_report_view(report)
    else:
        message = db.session.get(ChatMessage, int(report.targets['suspect_message_id']))
        view = private_message_report_view(private_message_view(message, variant=3, report=report))
    return {'type_': kind, **view}


def _integer_arg(name: str) -> int | None:
    """An optional number of the query; invalid_request for one that is no number."""
    given = request.args.get(name) or ''
    if given and not given.isdigit():
        raise Exception('invalid_request')
    return int(given) if given else None


@bp.route('/report/list')
def list_reports():
    """PagedResponse<ReportCombinedView>: the reports the person deals with (alpha's rule: the communities they
    moderate, or every one their role reaches; messages to those who administer users), of the kinds asked, newest
    first (oldest first for `old`); a community's reports to those who administer users where it is."""
    user = authorise_api_user(arguments.auth(), return_type='model')
    kinds = REPORT_KINDS.get(request.args.get('type_') or 'all')
    if kinds is None or request.args.get('sort') not in (None, '', 'default', 'new', 'old'):
        raise Exception('invalid_request')
    community_id, post_id = _integer_arg('community_id'), _integer_arg('post_id')
    if community_id is not None or post_id is not None or not user_access('administer all users', user.id):
        kinds = tuple(kind for kind in kinds if kind != 'private_message')
    domains = domains_for('administer all users', user.id)
    if post_id is not None or (domains is not None and not domains):
        kinds = tuple(kind for kind in kinds if kind != 'community')
    unresolved_only = request.args.get('unresolved_only') == 'true'
    found = []
    in_communities = [REPORT_CLAUSES[kind]() for kind in kinds if kind not in ('private_message', 'community')]
    if in_communities:
        found.append(v3._reports(user, community_id, unresolved_only).filter(or_(*in_communities)))
    if 'private_message' in kinds:
        messages = Report.query.filter(REPORT_CLAUSES['private_message']())
        if unresolved_only:
            messages = messages.filter(Report.status < REPORT_STATE_RESOLVED)
        found.append(without_hidden_reports(messages))
    if 'community' in kinds:
        communities = Report.query.filter(REPORT_CLAUSES['community'](), Scope(domains, [], None).report_clause())
        if community_id is not None:
            communities = communities.filter(Report.suspect_community_id == community_id)
        if unresolved_only:
            communities = communities.filter(Report.status < REPORT_STATE_RESOLVED)
        found.append(without_hidden_reports(communities))
    reports = Report.query.filter(or_(*[Report.id.in_(query.with_entities(Report.id)) for query in found])) \
        if found else Report.query.filter(Report.id.is_(None))
    if post_id is not None:
        reports = reports.filter(Report.suspect_post_id == post_id)
    if request.args.get('my_reports_only') == 'true':
        reports = reports.filter(Report.reporter_id == user.id)
    order = Report.created_at.asc() if request.args.get('sort') == 'old' else Report.created_at.desc()
    page, limit = paging.page(), paging.limit(DEFAULT_LIMIT)
    rows = reports.order_by(order, Report.id.desc()).offset((page - 1) * limit).limit(limit + 1).all()
    prime_reporters(rows[:limit])
    return answer(paging.paged([_report_view(report, user.id) for report in rows[:limit]], len(rows) > limit))


def _comment_counts(alpha: dict) -> dict:
    """A modlog comment's counts: its own, unless alpha shows it neutral (a comment the reader may not see)."""
    reply = db.session.get(PostReply, alpha['id']) if alpha.get('user_id') else None
    if reply is None:
        return {'comment_id': alpha['id'], 'score': 0, 'upvotes': 0, 'downvotes': 0, 'published': shapes.EPOCH,
                'child_count': 0}
    return reply_view(reply=reply, variant=2)


TARGETS = {'target_post': shapes.post, 'target_community': shapes.community, 'target_person': shapes.person,
           'target_comment': lambda alpha: shapes.comment(alpha, _comment_counts(alpha))}


def modlog_view(alpha: dict, list_name: str) -> dict | None:
    """ModlogView of one entry of alpha's modlog list `list_name`, or None for one whose object is gone."""
    kind, key, flag, flag_reverts, carried = MODLOG[list_name]
    if any(alpha.get(name) is None for name in carried):
        return None
    entry = alpha[key]
    return {'modlog': {'id': entry['id'], 'kind': kind,
                       'is_revert': bool(entry[flag]) if flag_reverts else not entry[flag],
                       'reason': entry.get('reason') or None, 'published_at': entry['when_'], 'child_count': 0},
            'moderator': shapes.person(alpha['moderator']) if alpha.get('moderator') else None,
            **{target: TARGETS[target](alpha[name]) for name, target in carried.items()}}


@bp.route('/modlog')
def modlog():
    """PagedResponse<ModlogView>: alpha's modlog, which shows each reader what the web modlog shows them, its lists
    merged newest first. A cursor is the last entry a page answered: each list is read from after it, at
    most `limit + 1` entries of each, so no cursor makes a list read more than a page."""
    kind = request.args.get('type_') or 'all'
    before, limit = paging.keyset(), paging.limit(DEFAULT_LIMIT)
    if kind in UNLOGGED:
        return answer(paging.paged([], False))
    if kind not in MODLOG_TYPES:
        raise Exception('invalid_request')
    raw = {**{name: request.args[name] for name in MODLOG_FILTERS if request.args.get(name)},
           'type_': MODLOG_TYPES[kind], 'page': 1, 'limit': limit + 1}
    for name in MODLOG_FILTERS:
        if name in raw and not raw[name].isdigit():
            raise Exception('invalid_request')
    alpha = get_modlog(arguments.auth(), {**raw, 'before': before} if before else raw)
    entries = sorted(((row[MODLOG[name][1]]['when_'], row[MODLOG[name][1]]['id'], name, row)
                      for name in MODLOG for row in alpha[name]), reverse=True, key=lambda entry: entry[:2])
    page = entries[:limit]
    views = [view for _, _, name, row in page if (view := modlog_view(row, name))]
    answered = {'items': views}
    if len(entries) > limit:
        answered['next_page'] = paging.keyset_cursor(datetime.fromisoformat(page[-1][0].rstrip('Z')), page[-1][1])
    return answer(answered)


def _person_response(person_id: int, viewer_id: int):
    """PersonResponse of an account as the viewer sees it."""
    return answer({'person_view': shapes.person_view(user_view(user=person_id, variant=2, user_id=viewer_id))})


@bp.route('/community/ban_user', methods=['POST'])
def ban_from_community():
    """v3's community ban (alpha's), Lemmy 1.0's names: `expires_at` in Unix seconds, `remove_or_restore_data`
    refused as v3 refuses `remove_data`."""
    person_id, viewer = v3.community_ban(arguments.fields(), 'expires_at', 'remove_or_restore_data')
    return _person_response(person_id, viewer)


@bp.route('/admin/ban', methods=['POST'])
def ban_person():
    """v3's site ban (alpha's), Lemmy 1.0's names: an expiry refused, `remove_or_restore_data` alpha's purge."""
    alpha = v3.site_ban(arguments.fields(), 'expires_at', 'remove_or_restore_data')
    return answer({'person_view': shapes.person_view(alpha['person_view'])})
