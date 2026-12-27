"""Mastodon's grouped notifications (v2, Mastodon 4.3), over the same notifications as v1
(app.mastodon.notifications). Each group is one notification (`ungrouped-<id>`, the group_key v1 gives it too): of the
kinds Mastodon groups PieFed notifies only follows.

PieFed holds no notification back as a request, so there are none to list, accept or dismiss, and the policy can be
set only to what it is: every kind accepted.
"""
import re

from flask import g, jsonify, request

from app.mastodon import bp
from app.mastodon.chats import chat_status
from app.mastodon.entities import timestamp
from app.mastodon.extras import POLICY
from app.mastodon.ids import status_id
from app.mastodon.kinds import TYPES
from app.mastodon.notifications import dismiss, own_shown, page_rows, shown, told_page, unread_count
from app.mastodon.paging import links
from app.models import ChatMessage
from app.oauth_server.protect import require_oauth

_GROUP_KEY = re.compile(r'ungrouped-(\d{1,10})')


def _results(told: list[tuple]) -> dict:
    """GroupedNotificationsResults of the notifications `told`, each (notification, author, subject) as
    app.mastodon.notifications.shown gives them."""
    page = told_page(told)
    accounts, statuses, groups = {}, {}, []
    for notification, author, subject in told:
        accounts.setdefault(author.id, page.account(author))
        entity_id = None
        if isinstance(subject, ChatMessage):
            entity = chat_status(subject, page.viewer_id)
            entity_id = entity['id']
            statuses.setdefault(entity_id, entity)
        elif subject is not None:
            entity_id = status_id(subject)
            if entity_id not in statuses:
                statuses[entity_id] = page.statuses([subject])[0]
        groups.append({'group_key': f'ungrouped-{notification.id}', 'notifications_count': 1,
                       'type': TYPES[notification.notif_type], 'most_recent_notification_id': notification.id,
                       'page_min_id': str(notification.id), 'page_max_id': str(notification.id),
                       'latest_page_notification_at': timestamp(notification.created_at),
                       'sample_account_ids': [str(author.id)], 'status_id': entity_id})
    return {'accounts': list(accounts.values()), 'statuses': list(statuses.values()), 'notification_groups': groups}


@bp.route('/api/v2/notifications')
@require_oauth('read:notifications')
def grouped_notifications():
    """A page of the person's notifications, as groups."""
    rows = page_rows()
    response = jsonify(_results(shown(rows, g.oauth_user.id)))
    if rows:
        response.headers['Link'] = links(str(rows[0].id), str(rows[-1].id))
    return response


def _group(group_key: str) -> tuple | None:
    """The person's notification a group key names, or None."""
    match = _GROUP_KEY.fullmatch(group_key)
    return own_shown(int(match.group(1))) if match else None


def _not_found():
    """Mastodon's 404 answer."""
    return jsonify({'error': 'Record not found'}), 404


@bp.route('/api/v2/notifications/<group_key>')
@require_oauth('read:notifications')
def notification_group(group_key):
    """One group."""
    told = _group(group_key)
    return jsonify(_results([told])) if told is not None else _not_found()


@bp.route('/api/v2/notifications/<group_key>/accounts')
@require_oauth('read:notifications')
def notification_group_accounts(group_key):
    """The accounts of a group: its one author."""
    told = _group(group_key)
    return jsonify([told_page([told]).account(told[1])]) if told is not None else _not_found()


@bp.route('/api/v2/notifications/<group_key>/dismiss', methods=['POST'])
@require_oauth('write:notifications')
def dismiss_notification_group(group_key):
    """Dismisses the group's one notification."""
    match = _GROUP_KEY.fullmatch(group_key)
    return dismiss(int(match.group(1))) if match else _not_found()


@bp.route('/api/v2/notifications/unread_count')
@require_oauth('read:notifications')
def unread_count_v2():
    """How many notifications are unread; each is a group, so v1's count."""
    return unread_count()


@bp.route('/api/v1/notifications/requests')
@require_oauth('read:notifications')
def notification_requests():
    """Always empty."""
    return jsonify([])


@bp.route('/api/v1/notifications/requests/merged')
@require_oauth('read:notifications')
def notification_requests_merged():
    """Nothing is ever pending, so nothing waits to be merged."""
    return jsonify({'merged': True})


@bp.route('/api/v1/notifications/requests/<request_id>')
@require_oauth('read:notifications')
def notification_request(request_id):
    """Never found."""
    return _not_found()


@bp.route('/api/v1/notifications/requests/<request_id>/accept', methods=['POST'])
@bp.route('/api/v1/notifications/requests/<request_id>/dismiss', methods=['POST'])
@require_oauth('write:notifications')
def answer_notification_request(request_id):
    """Never found."""
    return _not_found()


@bp.route('/api/v1/notifications/requests/accept', methods=['POST'])
@bp.route('/api/v1/notifications/requests/dismiss', methods=['POST'])
@require_oauth('write:notifications')
def answer_notification_requests():
    """Mastodon passes over an id that names no request; every id names none here."""
    return jsonify({})


_POLICY_FIELDS = ('for_not_following', 'for_not_followers', 'for_new_accounts', 'for_private_mentions',
                  'for_limited_accounts')


@bp.route('/api/v2/notifications/policy', methods=['PATCH'])
@require_oauth('write:notifications')
def update_notification_policy():
    """Every kind is accepted, and that is the one policy PieFed has: asking for it answers it, asking to filter or
    drop a kind is refused, since nothing would be filtered."""
    body = request.get_json(silent=True) if request.is_json else request.form
    fields = body if isinstance(body, dict) or body is request.form else {}
    for name in _POLICY_FIELDS:
        if name in fields and fields[name] != 'accept':
            return jsonify({'error': 'Validation failed: PieFed filters no notification, so every kind is accepted'}), \
                422
    return jsonify(POLICY)
