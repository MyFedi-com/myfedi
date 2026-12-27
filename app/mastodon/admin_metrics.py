"""Mastodon's admin dashboard: `measures`, `dimensions`, `retention` and the admin `trends`, computed from PieFed's own
rows.

Who sees what is the admin pages' rule: accounts as the admin users page lists them to the person, reports as the
reports queue does, and instances' and the site's figures only for whoever may change instance settings. A key the
person may not see, or one PieFed keeps nothing for, is left out, as Mastodon leaves out a key it does not know.

What PieFed keeps decides each number:
- `active_users` counts each account on the day it was last seen, so earlier days undercount;
- `interactions` are others' upvotes, and all comments and boosts, of posts by the accounts counted;
- `resolved_reports` count by the day a report was last changed (`Report.updated`, set at resolution);
- `retention` counts a cohort's accounts last seen on or after each period.
"""
import platform
from datetime import date, datetime, timedelta

from flask import current_app, g, jsonify, request
from sqlalchemy import Date, cast, func, select, text

from app.extensions import db
from app.constants import REPORT_STATE_RESOLVED
from app.mastodon import bp
from app.mastodon.admin import _forbidden, _may, _refused
from app.mastodon.entities import timestamp
from app.mastodon.trends import trend_links, trend_statuses, trend_tags
from app.models import Instance, Language, Post, PostBoost, PostReply, PostVote, Report, Tag, User, UserFollower
from app.oauth_server.protect import require_oauth
from app.reads import trends
from app.shared import admin as shared_admin
from app.storefront import hidden_instance_ids

MAX_DAYS = 366
DIMENSION_LIMIT, DIMENSION_MAX = 10, 50


def _fields() -> dict:
    """Mastodon's form: `keys[]`, and per key its own `key[id]` or `key[domain]`, from a form or a JSON body."""
    fields = {'keys': request.values.getlist('keys[]') or request.values.getlist('keys')}
    for name, value in request.values.items():
        if '[' in name and not name.endswith('[]'):
            key, _sep, sub = name.partition('[')
            fields.setdefault(key, {})[sub.rstrip(']')] = value
        elif name not in ('keys[]', 'keys'):
            fields[name] = value
    body = request.get_json(silent=True)
    if isinstance(body, dict):
        fields.update(body)
    if not isinstance(fields.get('keys'), list):
        fields['keys'] = []
    return fields


def _day(raw) -> date | None:
    """An ISO date or time's day, or None."""
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError:
        return None


def _range(fields: dict):
    """The days asked, start and end included, or a refusal: at most a year."""
    start, end = _day(fields.get('start_at')), _day(fields.get('end_at'))
    if start is None or end is None or end < start:
        return None, _refused('Validation failed: start_at and end_at must be dates, the end not before the start')
    if (end - start).days >= MAX_DAYS:
        return None, _refused(f'Validation failed: at most {MAX_DAYS} days')
    return (start, end), None


def _midnight(day: date) -> datetime:
    """The start of a day."""
    return datetime(day.year, day.month, day.day)


def _counts(query, column, start: date, end: date) -> dict:
    """`query`'s rows a day, by `column`, from `start` to `end`."""
    rows = query.filter(column >= _midnight(start), column < _midnight(end + timedelta(days=1))) \
        .with_entities(cast(column, Date), func.count()).group_by(cast(column, Date)).all()
    return {day: count for day, count in rows}


def _measure(key: str, series, start: date, end: date, unit=None) -> dict:
    """Mastodon's Admin::Measure from `series(start, end)` (a day -> count map), with the same span before it."""
    span = (end - start).days + 1
    counts = series(start, end)
    previous = series(start - timedelta(days=span), start - timedelta(days=1))
    data = [{'date': timestamp(_midnight(start + timedelta(days=n))),
             'value': str(counts.get(start + timedelta(days=n), 0))} for n in range(span)]
    total = sum(counts.values())
    return {'key': key, 'unit': unit, 'total': str(total), 'human_value': str(total),
            'previous_total': str(sum(previous.values())), 'data': data}


def _local_accounts():
    """The local accounts the admin users page lists the person, or None when they administer none."""
    people = shared_admin.accounts(g.oauth_user)
    return people.filter(User.ap_id.is_(None)) if people is not None else None


def _instance(fields: dict, key: str) -> Instance | None:
    """The instance `key[domain]` names, if the person may see instances and this storefront shows it."""
    domain = (fields.get(key) or {}).get('domain') if isinstance(fields.get(key), dict) else None
    if not domain or not _may('change instance settings', False) or not shared_admin.may_change_federation(
            g.oauth_user):
        return None
    instance = Instance.query.filter(func.lower(Instance.domain) == str(domain).strip().lower()).first()
    return instance if instance is not None and instance.id not in hidden_instance_ids() else None


def _tag(fields: dict, key: str) -> Tag | None:
    """The hashtag `key[id]` names, or None for none or a banned one."""
    raw = (fields.get(key) or {}).get('id') if isinstance(fields.get(key), dict) else None
    tag = db.session.get(Tag, int(raw)) if str(raw or '').isdigit() and int(raw) < 2 ** 31 else None
    return tag if tag is not None and not tag.banned else None


def _summed(*serieses):
    """One day -> count function adding up several."""
    def series(start, end):
        total = {}
        for each in serieses:
            for day, count in each(start, end).items():
                total[day] = total.get(day, 0) + count
        return total
    return series


def _series_of(key: str, fields: dict):
    """The day -> count function for `key`, or None when the person may not see it or PieFed keeps nothing for it."""
    users_page = _may('administer all users', False)
    if key in ('new_users', 'active_users', 'interactions') and users_page:
        people = _local_accounts()
        if people is None:
            return None
        if key == 'new_users':
            return lambda start, end: _counts(people, User.created, start, end)
        if key == 'active_users':
            return lambda start, end: _counts(people, User.last_seen, start, end)
        theirs = Post.query.filter(Post.user_id.in_(people.with_entities(User.id))).with_entities(Post.id)
        return _summed(
            lambda start, end: _counts(PostVote.query.filter(PostVote.post_id.in_(theirs), PostVote.effect > 0,
                                                             PostVote.user_id != PostVote.author_id),
                                       PostVote.created_at, start, end),
            lambda start, end: _counts(PostReply.query.filter(PostReply.post_id.in_(theirs)), PostReply.created_at,
                                       start, end),
            lambda start, end: _counts(PostBoost.query.filter(PostBoost.post_id.in_(theirs)), PostBoost.created_at,
                                       start, end))
    if key in ('opened_reports', 'resolved_reports') and users_page:
        reports = shared_admin.reports(g.oauth_user, 'any')
        if reports is None:
            return None
        reports = reports.order_by(None)
        if key == 'opened_reports':
            return lambda start, end: _counts(reports, Report.created_at, start, end)
        resolved = reports.filter(Report.status == REPORT_STATE_RESOLVED)
        return lambda start, end: _counts(resolved, Report.updated, start, end)
    if key in ('tag_accounts', 'tag_uses', 'tag_servers'):
        tag = _tag(fields, key)
        if tag is None:
            return None
        tagged = trends.tagged(g.oauth_user, tag.name)
        counted = {'tag_uses': func.count(), 'tag_accounts': func.count(func.distinct(Post.user_id)),
                   'tag_servers': func.count(func.distinct(Post.instance_id))}[key]

        def series(start, end):
            rows = tagged.filter(Post.posted_at >= _midnight(start), Post.posted_at < _midnight(end + timedelta(days=1))) \
                .with_entities(cast(Post.posted_at, Date), counted).group_by(cast(Post.posted_at, Date)).all()
            return {day: count for day, count in rows}
        return series
    if key.startswith('instance_'):
        instance = _instance(fields, key)
        if instance is None:
            return None
        remote = select(User.id).where(User.instance_id == instance.id)
        queries = {
            'instance_accounts': (User.query.filter(User.instance_id == instance.id), User.created),
            'instance_statuses': (Post.query.filter(Post.instance_id == instance.id), Post.posted_at),
            'instance_media_attachments': (Post.query.filter(Post.instance_id == instance.id,
                                                             Post.image_id.isnot(None)), Post.posted_at),
            'instance_reports': (Report.query.filter(Report.source_instance_id == instance.id), Report.created_at),
            'instance_follows': (UserFollower.query.filter(UserFollower.is_inward.is_(False),
                                                           UserFollower.remote_user_id.in_(remote)),
                                 UserFollower.created_at),
            'instance_followers': (UserFollower.query.filter(UserFollower.is_inward.is_(True),
                                                             UserFollower.remote_user_id.in_(remote)),
                                   UserFollower.created_at),
        }
        if key not in queries:
            return None
        query, column = queries[key]
        return lambda start, end: _counts(query, column, start, end)
    return None


@bp.route('/api/v1/admin/measures', methods=['POST'])
@require_oauth('admin:read')
def admin_measures():
    """Mastodon's Admin::Measure for each key asked (at most 20) that the person may see."""
    if not (_may('administer all users', False) or _may('change instance settings', False)):
        return _forbidden()
    fields = _fields()
    days, refusal = _range(fields)
    if refusal:
        return refusal
    start, end = days
    answer = []
    for key in dict.fromkeys(str(key) for key in fields['keys'][:20]):
        series = _series_of(key, fields)
        if series is not None:
            answer.append(_measure(key, series, start, end))
    return jsonify(answer)


def _limit(fields: dict) -> int:
    """How many entries a dimension lists."""
    raw = str(fields.get('limit', ''))
    return min(max(int(raw), 1), DIMENSION_MAX) if raw.isdigit() else DIMENSION_LIMIT


def _entries(rows, human=None) -> list[dict]:
    """Mastodon's dimension entries from (key, count) rows; `human` names a key for people."""
    return [{'key': str(key), 'human_key': str(human(key) if human else key), 'value': str(value)}
            for key, value in rows]


def _language_name(code) -> str:
    """A language's name, or its code when it is not known here."""
    language = Language.query.filter_by(code=code).first()
    return language.name if language is not None else str(code)


def _in(column, start: date, end: date):
    """The clauses keeping `column` within the days, both included."""
    return [column >= _midnight(start), column < _midnight(end + timedelta(days=1))]


def _dimension(key: str, fields: dict, start: date, end: date, limit: int) -> list[dict] | None:
    """The largest groups of what `key` divides by, or None when the person may not see it or PieFed keeps nothing for
    it."""
    users_page = _may('administer all users', False)
    settings = _may('change instance settings', False) and shared_admin.may_change_federation(g.oauth_user)
    if key == 'languages' and users_page:
        people = _local_accounts()
        if people is None:
            return None
        rows = people.filter(*_in(User.created, start, end), User.interface_language.isnot(None)) \
            .with_entities(User.interface_language, func.count()).group_by(User.interface_language) \
            .order_by(func.count().desc(), User.interface_language).limit(limit).all()
        return _entries(rows, _language_name)
    if key == 'servers' and settings:
        rows = db.session.query(Instance.domain, func.count(Post.id)).join(Post, Post.instance_id == Instance.id) \
            .filter(*_in(Post.posted_at, start, end), Instance.id.not_in(hidden_instance_ids())) \
            .group_by(Instance.domain).order_by(func.count(Post.id).desc(), Instance.domain).limit(limit).all()
        return _entries(rows)
    if key == 'space_usage' and settings:
        size = db.session.execute(text('SELECT pg_database_size(current_database())')).scalar()
        return [{'key': 'postgresql', 'human_key': 'PostgreSQL', 'value': str(size), 'unit': 'bytes',
                 'human_value': f'{size / 1048576:.1f} MB'}]
    if key == 'software_versions' and settings:
        postgres = db.session.execute(text('SHOW server_version')).scalar()
        return [{'key': 'piefed', 'human_key': 'PieFed', 'value': str(current_app.config.get('VERSION', ''))},
                {'key': 'python', 'human_key': 'Python', 'value': platform.python_version()},
                {'key': 'postgresql', 'human_key': 'PostgreSQL', 'value': str(postgres)}]
    if key in ('tag_servers', 'tag_languages'):
        tag = _tag(fields, key)
        if tag is None:
            return None
        tagged = trends.tagged(g.oauth_user, tag.name).filter(*_in(Post.posted_at, start, end))
        if key == 'tag_servers':
            rows = tagged.join(Instance, Instance.id == Post.instance_id) \
                .filter(Instance.id.not_in(hidden_instance_ids())) \
                .with_entities(Instance.domain, func.count()).group_by(Instance.domain) \
                .order_by(func.count().desc(), Instance.domain).limit(limit).all()
            return _entries(rows)
        rows = tagged.join(Language, Language.id == Post.language_id) \
            .with_entities(Language.code, func.count()).group_by(Language.code) \
            .order_by(func.count().desc(), Language.code).limit(limit).all()
        return _entries(rows, _language_name)
    if key in ('instance_accounts', 'instance_languages'):
        instance = _instance(fields, key)
        if instance is None:
            return None
        if key == 'instance_accounts':
            rows = User.query.filter(User.instance_id == instance.id, User.deleted.is_(False)) \
                .order_by(User.num_followers.desc().nullslast(), User.id).limit(limit) \
                .with_entities(User.user_name, func.coalesce(User.num_followers, 0)).all()
            return _entries(rows)
        rows = Post.query.filter(Post.instance_id == instance.id, *_in(Post.posted_at, start, end)) \
            .join(Language, Language.id == Post.language_id).with_entities(Language.code, func.count()) \
            .group_by(Language.code).order_by(func.count().desc(), Language.code).limit(limit).all()
        return _entries(rows, _language_name)
    return None


@bp.route('/api/v1/admin/dimensions', methods=['POST'])
@require_oauth('admin:read')
def admin_dimensions():
    """Mastodon's Admin::Dimension for each key asked (at most 20) that the person may see."""
    if not (_may('administer all users', False) or _may('change instance settings', False)):
        return _forbidden()
    fields = _fields()
    days, refusal = _range(fields)
    if refusal:
        return refusal
    start, end = days
    limit = _limit(fields)
    answer = []
    for key in dict.fromkeys(str(key) for key in fields['keys'][:20]):
        data = _dimension(key, fields, start, end, limit)
        if data is not None:
            answer.append({'key': key, 'data': data})
    return jsonify(answer)


def _periods(start: date, end: date, monthly: bool) -> list[date]:
    """The first day of each day or month from `start` to `end`."""
    periods, day = [], start.replace(day=1) if monthly else start
    while day <= end:
        periods.append(day)
        day = (day.replace(day=28) + timedelta(days=4)).replace(day=1) if monthly else day + timedelta(days=1)
    return periods


@bp.route('/api/v1/admin/retention', methods=['POST'])
@require_oauth('admin:read')
def admin_retention():
    """Mastodon's cohorts: the accounts made in each period, and the share of them seen on or after each later one."""
    if not _may('administer all users', False):
        return _forbidden()
    fields = _fields()
    days, refusal = _range(fields)
    if refusal:
        return refusal
    people = _local_accounts()
    if people is None:
        return _forbidden()
    monthly = fields.get('frequency') == 'month'
    periods = _periods(*days, monthly)[:12 if monthly else 31]
    answer = []
    for index, period in enumerate(periods):
        period_end = periods[index + 1] if index + 1 < len(periods) else \
            (_periods(period, period + timedelta(days=31), True)[1] if monthly else period + timedelta(days=1))
        cohort = people.filter(User.created >= _midnight(period), User.created < _midnight(period_end))
        size = cohort.count()
        data = []
        for later in periods[index:]:
            seen = cohort.filter(User.last_seen >= _midnight(later)).count() if size else 0
            data.append({'date': timestamp(_midnight(later)), 'rate': seen / size if size else 0.0,
                         'value': str(seen)})
        answer.append({'period': timestamp(_midnight(period)), 'frequency': 'month' if monthly else 'day',
                       'data': data})
    return jsonify(answer)


@bp.route('/api/v1/admin/trends/<any(tags, statuses, links):kind>')
@require_oauth('admin:read')
def admin_trends(kind):
    """What is trending, as the public trends show it the person; nothing waits for review (PieFed reviews none), so
    every tag is trendable, usable and listable."""
    if not _may('administer all users', False):
        return _forbidden()
    if kind == 'tags':
        return jsonify([{**entry, 'trendable': True, 'usable': True, 'requires_review': False, 'listable': True}
                        for entry in trend_tags(g.oauth_user)])
    return jsonify(trend_statuses(g.oauth_user) if kind == 'statuses' else trend_links(g.oauth_user))


@bp.route('/api/v1/admin/trends/<any(tags, statuses, links):kind>/<int:_ref>/<any(approve, reject):_change>',
          methods=['POST'])
@bp.route('/api/v1/admin/trends/links/publishers/<int:_ref>/<any(approve, reject):_change>', methods=['POST'],
          defaults={'kind': 'publishers'})
@require_oauth('admin:write')
def admin_trend_review(kind, _ref, _change):
    """Always refused: PieFed reviews no trends."""
    if not _may('administer all users', True):
        return _forbidden()
    return _refused('Validation failed: PieFed reviews no trends: ban a hashtag to keep it off them')


@bp.route('/api/v1/admin/trends/links/publishers')
@require_oauth('admin:read')
def admin_trend_publishers():
    """Always empty: PieFed reviews no publishers."""
    return _forbidden() if not _may('administer all users', False) else jsonify([])

