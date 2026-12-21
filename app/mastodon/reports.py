"""Reports from Mastodon apps (POST /api/v1/reports; Pixelfed's own is in app.mastodon.pixelfed). A reported status is a
report on its post or comment, made by the shared function the web and the alpha API use (app.shared.post.report_post,
app.shared.reply.report_reply), so its community's moderators are told as they are of any report; an account reported
with no status is a report on the person (app.shared.user.report_user), for the site's user administrators.

What may be reported is what the reporter may read: a status they cannot see is refused as if it were not there."""
from flask import g, jsonify, request

from app.constants import SRC_API
from app.local_only import found_here
from app.mastodon import bp, ids
from app.mastodon.entities import account, timestamp
from app.mastodon.errors import failure
from app.mastodon.timelines import readable
from app.models import Post, User
from app.oauth_server.protect import require_oauth
from app.shared import post as shared_post, reply as shared_reply, user as shared_user
from app.utils import Authorised

_PG_INT_MAX = 2 ** 31 - 1

# Mastodon's categories, as the report's reasons say them (the web's report form writes its reasons as words too)
CATEGORIES = {'spam': 'Spam', 'legal': 'Illegal content', 'violation': 'Breaks the rules', 'other': 'Other'}


def _refused(reason: str = 'Validation failed'):
    return jsonify({'error': reason}), 422


def _not_found():
    return jsonify({'error': 'Record not found'}), 404


def _person(raw) -> User | None:
    raw = str(raw or '')
    if not raw.isdigit() or int(raw) > _PG_INT_MAX:
        return None
    person = found_here(User, int(raw))
    return person if person is not None and not person.deleted else None


def _report_statuses(rows, reasons: str, description: str, forward: bool):
    """Each row reported through its shared function; the first report made."""
    made = []
    for row in rows:
        input = {'reason': reasons, 'description': description, 'report_remote': forward}
        report_on = shared_post.report_post if isinstance(row, Post) else shared_reply.report_reply
        _reporter, report = report_on(row, input, SRC_API, Authorised(g.oauth_user))
        made.append(report)
    return made[0]


@bp.route('/api/v1/reports', methods=['POST'])
@require_oauth('write:reports')
def create_report():
    # a JSON body, a form, or the query string (PixelDroid names its report there), merged
    fields = {**request.args.to_dict(flat=False), **request.form.to_dict(flat=False)}
    body = request.get_json(silent=True)
    if isinstance(body, dict):
        fields.update(body)
    def one(name):
        value = fields.get(name)
        return value[0] if isinstance(value, list) and value and name not in ('status_ids', 'status_ids[]') else value
    if one('account_id') in (None, ''):
        return _refused('Validation failed: account_id is required')
    person = _person(one('account_id'))
    if person is None:
        return _not_found()
    if person.id == g.oauth_user.id:
        return _refused('cannot_report_self')
    status_ids = fields.get('status_ids', fields.get('status_ids[]', []))
    if not isinstance(status_ids, list):
        return _refused('Validation failed: status_ids is a list')
    category = one('category') or 'other'
    if category not in CATEGORIES:
        return _refused('Validation failed: unknown category')
    comment = str(one('comment') or '')
    forward = str(one('forward')).lower() in ('true', '1')
    # the account's own statuses among those named, as Mastodon keeps them; any other is left out
    rows = [row for row in (ids.find_status(str(raw)) for raw in status_ids)
            if row is not None and readable(row, g.oauth_user.id) and row.user_id == person.id]
    try:
        report = _report_statuses(rows, CATEGORIES[category], comment, forward) if rows else \
            shared_user.report_user(person, CATEGORIES[category], comment, SRC_API, Authorised(g.oauth_user),
                                    forward)
    except Exception as error:
        return failure(error)
    return jsonify({'id': str(report.id), 'action_taken': False, 'action_taken_at': None, 'category': category,
                    'comment': comment, 'forwarded': forward, 'created_at': timestamp(report.created_at),
                    'status_ids': [ids.status_id(row) for row in rows], 'rule_ids': None,
                    'target_account': account(person, g.oauth_user.id)})

