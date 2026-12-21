"""Reports from PeerTube's app (spec 2026-11-30-peertube-pixelfed-completion §3.1, §3.2): POST /abuses reports a video, a
comment or an account through PieFed's report (app.shared.post.report_post, app.shared.reply.report_reply,
app.shared.user.report_user), with their checks, as the Mastodon API's reports do; the person's own reports are listed
back to them. What may be reported is what the reporter may read: anything else is refused as not there.

PeerTube's moderators handle reports through the rest of /abuses, which PieFed's moderators do on the web
(app.peertube.absent)."""
from flask import g, jsonify, request
from sqlalchemy import desc

from app.extensions import db
from app.constants import REPORT_STATE_APPEALED, REPORT_STATE_DISCARDED, REPORT_STATE_ESCALATED, REPORT_STATE_NEW, \
    REPORT_STATE_RESOLVED, SRC_API
from app.local_only import found_here
from app.mastodon.timelines import readable
from app.models import Post, PostReply, Report, User
from app.peertube import bp, entities
from app.peertube.auth import failure, signed_in
from app.peertube.entities import find_video, not_found, problem
from app.shared import post as shared_post, reply as shared_reply, user as shared_user
from app.utils import Authorised

MAX_REASON = 3000   # PeerTube's own limit on a report's reason
PREDEFINED = {'violentOrAbusive': 'Violent or abusive', 'hatefulOrAbusive': 'Hateful or abusive',
              'spamOrMisleading': 'Spam or misleading', 'privacy': 'Privacy', 'rights': 'Rights',
              'serverRules': 'Breaks the rules', 'thumbnails': 'Thumbnails', 'captions': 'Captions'}
# PieFed's report status (new, escalated, appealed, resolved, discarded: app.constants) as PeerTube's state
STATES = {REPORT_STATE_RESOLVED: {'id': 3, 'label': 'Accepted'}, REPORT_STATE_DISCARDED: {'id': 2, 'label': 'Rejected'}}
PENDING = {'id': 1, 'label': 'Pending'}
STATE_FILTER = {'1': [REPORT_STATE_NEW, REPORT_STATE_ESCALATED, REPORT_STATE_APPEALED], '2': [REPORT_STATE_DISCARDED],
                '3': [REPORT_STATE_RESOLVED]}


def _fields() -> dict:
    fields = request.get_json(silent=True)
    return fields if isinstance(fields, dict) else {}


def _target_id(fields: dict, name: str):
    """`fields[name]['id']` as text, or None when there is no such object."""
    target = fields.get(name)
    if not isinstance(target, dict) or target.get('id') in (None, ''):
        return None
    return str(target['id'])


def _comment(key: str) -> PostReply | None:
    """A comment this reader may read, on a video they may play, by its id."""
    if not key.isdigit() or int(key) > 2 ** 31 - 1:
        return None
    reply = db.session.get(PostReply, int(key))
    if reply is None or reply.deleted or not readable(reply, g.oauth_user.id) or \
            find_video(str(reply.post_id)) is None:
        return None
    return reply


def _account(key: str) -> User | None:
    if not key.isdigit() or int(key) > 2 ** 31 - 1:
        return None
    person = found_here(User, int(key))
    return person if person is not None and not person.deleted else None


@bp.route('/api/v1/abuses', methods=['POST'])
@signed_in('write')
def report():
    fields = _fields()
    reason = fields.get('reason')
    if not isinstance(reason, str) or len(reason.strip()) < 2 or len(reason) > MAX_REASON:
        return problem(400, 'invalid_request', f'reason is required, 2 to {MAX_REASON} characters')
    named = fields.get('predefinedReasons') or []
    if not isinstance(named, list) or any(name not in PREDEFINED for name in named):
        return problem(400, 'invalid_request', 'predefinedReasons names an unknown reason')
    reasons = ', '.join(PREDEFINED[name] for name in named) or reason.strip()
    targets = {name: _target_id(fields, name) for name in ('video', 'comment', 'account')}
    if sum(1 for key in targets.values() if key is not None) != 1:
        return problem(400, 'invalid_request', 'name one video, comment or account')
    auth = Authorised(g.oauth_user)
    detail = {'reason': reasons, 'description': reason.strip(), 'report_remote': True}
    try:
        if targets['video'] is not None:
            post = find_video(targets['video'])
            if post is None:
                return not_found()
            _uid, made = shared_post.report_post(post, detail, SRC_API, auth)
        elif targets['comment'] is not None:
            reply = _comment(targets['comment'])
            if reply is None:
                return not_found()
            _uid, made = shared_reply.report_reply(reply, detail, SRC_API, auth)
        else:
            person = _account(targets['account'])
            if person is None:
                return not_found()
            made = shared_user.report_user(person, reasons, reason.strip(), SRC_API, auth)
    except Exception as error:   # oneself, a duplicate, someone already assessed, another refusal of the shared report
        return failure(error)
    return jsonify({'abuse': {'id': made.id}})


def _video_of(post_id) -> dict | None:
    post = db.session.get(Post, post_id) if post_id else None
    if post is None or not entities.is_video(post):
        return None
    return {'id': post.id, 'uuid': entities.video_uuid(post), 'shortUUID': entities.video_uuid(post),
            'name': post.title, 'nsfw': bool(post.nsfw or post.nsfl), 'deleted': False, 'blacklisted': False}


def _abuse(row: Report) -> dict:
    """One of the person's own reports, naming only what they may still read."""
    reply = db.session.get(PostReply, row.suspect_post_reply_id) if row.suspect_post_reply_id else None
    comment = None
    if reply is not None and not reply.deleted and readable(reply, g.oauth_user.id):
        comment = {'id': reply.id, 'threadId': reply.root_id or reply.id, 'text': reply.body_html or '',
                   'deleted': False, 'video': _video_of(reply.post_id)}
    flagged = found_here(User, row.suspect_user_id) if row.suspect_user_id else None
    return {'id': row.id, 'reason': row.description or row.reasons or '', 'predefinedReasons': [],
            'reporterAccount': entities.account(g.oauth_user), 'state': STATES.get(row.status, PENDING),
            'moderationComment': None, 'video': _video_of(row.suspect_post_id), 'comment': comment,
            'flaggedAccount': entities.account(flagged) if flagged is not None and not flagged.deleted else None,
            'countReportsForReporter': None, 'countReportsForReportee': None, 'countMessages': 0,
            'createdAt': entities.timestamp(row.created_at), 'updatedAt': entities.timestamp(row.updated or
                                                                                          row.created_at)}


@bp.route('/api/v1/users/me/abuses')
@signed_in()
def my_abuses():
    query = Report.query.filter(Report.reporter_id == g.oauth_user.id)
    if (wanted := request.args.get('id', '')).isdigit() and len(wanted) <= 10:
        query = query.filter(Report.id == int(wanted))
    if (state := request.args.get('state', '')) in STATE_FILTER:
        query = query.filter(Report.status.in_(STATE_FILTER[state]))
    order = Report.created_at if request.args.get('sort') == 'createdAt' else desc(Report.created_at)
    return entities.paged(query.order_by(order, Report.id), _abuse)


def _own(abuse_id: int) -> Report | None:
    row = db.session.get(Report, abuse_id)
    return row if row is not None and row.reporter_id == g.oauth_user.id else None


@bp.route('/api/v1/abuses/<int:abuse_id>/messages')
@signed_in()
def abuse_messages(abuse_id):
    """A report's conversation with the moderators: PieFed's reports have none."""
    return entities.empty() if _own(abuse_id) is not None else not_found()


@bp.route('/api/v1/abuses/<int:abuse_id>/messages', methods=['POST'])
@signed_in('write')
def add_abuse_message(abuse_id):
    if _own(abuse_id) is None:
        return not_found()
    return problem(403, 'forbidden', 'Reports here carry no messages: the moderators answer on the web')


@bp.route('/api/v1/abuses/<int:abuse_id>/messages/<int:abuse_message_id>', methods=['DELETE'])
@signed_in('write')
def delete_abuse_message(abuse_id, abuse_message_id):
    return not_found()   # no message is kept, the person's own report's or any other
