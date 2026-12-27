"""Mastodon's features PieFed has no form of, answered as a server with nothing in them does: an empty list, 404 for a
thing asked for by id, and 422 for a write that would make one. Never a success for a write that did not happen.

- lists: a list is a community the person joined (app.mastodon.extras), so none is made or renamed here,
  and it holds no accounts.
- collections (Mastodon 4.6), annual reports (Wrapstodon) and async refreshes: none are kept.
- an announcement's reactions: the site's one announcement is its admin's banner, which takes none.
- filters' statuses (v2): PieFed's filters are keywords (app.mastodon.filters).
"""
from flask import jsonify

from app.local_only import hidden_here
from app.mastodon import bp
from app.mastodon.extras import ANNOUNCEMENT_ID, _joined
from app.mastodon.filters import _filter as own_filter
from app.mastodon.relations import _person
from app.models import Community
from app.oauth_server.protect import require_oauth
from app.utils import get_setting

_PG_INT_MAX = 2 ** 31 - 1


def _not_found():
    """Mastodon's 404 answer."""
    return jsonify({'error': 'Record not found'}), 404


def _refuse(reason: str):
    """Mastodon's 422 answer, saying why."""
    return jsonify({'error': f'Validation failed: {reason}'}), 422


def _joined_list(list_id: int):
    """The community the person joined that a list's id names, or None."""
    community = _joined().filter(Community.id == list_id).first() if list_id <= _PG_INT_MAX else None
    return community if community is not None and not hidden_here(community, True) else None


LISTS_ARE_COMMUNITIES = 'a list is a community you joined: join or leave the community instead'


@bp.route('/api/v1/lists', methods=['POST'])
@require_oauth('write:lists')
def create_list():
    """Always refused: LISTS_ARE_COMMUNITIES."""
    return _refuse(LISTS_ARE_COMMUNITIES)


@bp.route('/api/v1/lists/<int:list_id>', methods=['PUT', 'DELETE'])
@bp.route('/api/v1/lists/<int:list_id>/accounts', methods=['POST', 'DELETE'])
@require_oauth('write:lists')
def change_list(list_id):
    """Always refused, or not found for a list that is not the person's."""
    return _refuse(LISTS_ARE_COMMUNITIES) if _joined_list(list_id) is not None else _not_found()


@bp.route('/api/v1/lists/<int:list_id>/accounts')
@require_oauth('read:lists')
def list_accounts(list_id):
    """Always empty: a list holds no accounts."""
    return jsonify([]) if _joined_list(list_id) is not None else _not_found()


@bp.route('/api/v1/accounts/<int:account_id>/collections')
@bp.route('/api/v1/accounts/<int:account_id>/in_collections')
@require_oauth('read:collections', optional=True)
def account_collections(account_id):
    """Always empty."""
    return jsonify({'collections': []}) if _person(account_id) is not None else _not_found()


@bp.route('/api/v1/collections', methods=['POST'])
@require_oauth('write:collections')
def create_collection():
    """Always refused."""
    return _refuse('PieFed keeps no collections')


@bp.route('/api/v1/collections/<collection_id>')
@require_oauth('read:collections', optional=True)
def collection(collection_id):
    """Never found."""
    return _not_found()


@bp.route('/api/v1/collections/<collection_id>', methods=['PATCH', 'DELETE'])
@bp.route('/api/v1/collections/<collection_id>/items', methods=['POST'])
@bp.route('/api/v1/collections/<collection_id>/items/<item_id>', methods=['DELETE'])
@bp.route('/api/v1/collections/<collection_id>/items/<item_id>/revoke', methods=['POST'])
@require_oauth('write:collections')
def change_collection(collection_id, item_id=None):
    """Never found."""
    return _not_found()


@bp.route('/api/v1/annual_reports')
@require_oauth('read:accounts')
def annual_reports():
    """Always empty."""
    return jsonify({'annual_reports': [], 'accounts': [], 'statuses': []})


@bp.route('/api/v1/annual_reports/<year>')
@require_oauth('read:accounts')
def annual_report(year):
    """Never found."""
    return _not_found()


@bp.route('/api/v1/annual_reports/<year>/state')
@require_oauth('read:accounts')
def annual_report_state(year):
    """Always ineligible, so an app offers the person no report."""
    return jsonify({'state': 'ineligible'})


@bp.route('/api/v1/annual_reports/<year>/generate', methods=['POST'])
@require_oauth('write:accounts')
def generate_annual_report(year):
    """Always refused."""
    return _refuse('PieFed makes no annual report')


@bp.route('/api/v1/annual_reports/<year>/read', methods=['POST'])
@require_oauth('write:accounts')
def read_annual_report(year):
    """Never found."""
    return _not_found()


@bp.route('/api/v1_alpha/async_refreshes/<refresh_id>')
@require_oauth('read')
def async_refresh(refresh_id):
    """Never found."""
    return _not_found()


@bp.route('/api/v1/announcements/<announcement_id>/reactions/<emoji_name>', methods=['PUT', 'DELETE'])
@require_oauth('write:favourites')
def announcement_reaction(announcement_id, emoji_name):
    """Always refused, or not found when no announcement is set."""
    if announcement_id != ANNOUNCEMENT_ID or not get_setting('announcement_html'):
        return _not_found()
    return _refuse("the site's announcement takes no reactions")


@bp.route('/api/v2/filters/<filter_id>/statuses')
@require_oauth('read:filters')
def filter_statuses(filter_id):
    """Always empty for a filter of the person's."""
    return jsonify([]) if own_filter(filter_id) is not None else _not_found()


@bp.route('/api/v2/filters/<filter_id>/statuses', methods=['POST'])
@require_oauth('write:filters')
def add_filter_status(filter_id):
    """Always refused for a filter of the person's."""
    if own_filter(filter_id) is None:
        return _not_found()
    return _refuse("PieFed's filters are keywords and hold no statuses")


@bp.route('/api/v2/filters/statuses/<filter_status_id>')
@require_oauth('read:filters')
def filter_status(filter_status_id):
    """Never found."""
    return _not_found()


@bp.route('/api/v2/filters/statuses/<filter_status_id>', methods=['DELETE'])
@require_oauth('write:filters')
def remove_filter_status(filter_status_id):
    """Never found."""
    return _not_found()

