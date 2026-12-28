"""Keyword filters from a Mastodon app, kept as PieFed's own (app.models.Filter), so the web's filter page and an app
show and change the same ones.

A v2 filter's contexts home, public and thread are PieFed's home feed, posts in communities and comments; it must name
one of them, and notifications and account are left out. Its action hide is "hide completely", warn and blur
"semi-transparent"; its expiry is a date. A keyword's id is the filter's id times 1000 plus its line (from 1). v1's
filters are one keyword each, named by that id; one made here is a PieFed filter titled by its keyword. A keyword
matches as a whole word or phrase unless the app says whole_word false, which app.keyword_filters.AnywhereKeyword
carries.
"""
import math
from datetime import date, timedelta

from flask import g, jsonify, request
from sqlalchemy import or_

from app.extensions import cache, db
from app.keyword_filters import AnywhereKeyword, keyword_in_text
from app.mastodon import bp
from app.models import Filter
from app.oauth_server.protect import require_oauth
from app.utils import filtered_out_communities, user_filters_home, user_filters_posts, user_filters_replies

KEYWORD_SLOTS = 1000
MAX_KEYWORDS = 500  # the web form's limit on all of a filter's keywords together (KeywordFilterEditForm)
TITLE_LENGTH = (3, 50)
CONTEXTS = {'home': 'filter_home', 'public': 'filter_posts', 'thread': 'filter_replies'}
UNKEPT_CONTEXTS = ('notifications', 'account')
ACTIONS = {'warn': 0, 'blur': 0, 'hide': 1}
_PG_BIGINT_MAX = 2 ** 63 - 1


class Refused(Exception):
    """A filter refused; its text is the reason `_answer` gives the app."""


def _fields() -> dict:
    """The request's fields: a JSON object, or a form's, with Rails' list names (context[], and keywords_attributes as
    keywords_attributes[][keyword] or keywords_attributes[0][keyword]) made lists."""
    body = request.get_json(silent=True)
    if isinstance(body, dict):
        return body
    form, fields, attributes = request.form, {}, {}
    for name in form:
        values = form.getlist(name)
        if name.startswith('keywords_attributes['):
            parts = name[len('keywords_attributes['):].rstrip(']').split('][')
            index, key = (parts[0], parts[1]) if len(parts) == 2 else ('', parts[0])
            for position, value in enumerate(values):
                attributes.setdefault(index or str(position), {})[key] = value
        elif name.endswith('[]'):
            fields[name[:-2]] = values
        else:
            fields[name] = values[-1]
    if attributes:
        fields['keywords_attributes'] = [attributes[key] for key in sorted(attributes, key=lambda k: (len(k), k))]
    return fields


def _title(value) -> str:
    """A filter's title, refused outside TITLE_LENGTH."""
    title = str(value or '').strip()
    if not TITLE_LENGTH[0] <= len(title) <= TITLE_LENGTH[1]:
        raise Refused(f'Validation failed: a title is {TITLE_LENGTH[0]} to {TITLE_LENGTH[1]} characters')
    return title


def _contexts(value) -> dict:
    """The filter's contexts: Mastodon's notifications and account have no counterpart here and are left out (apps
    tick every context), but a filter needs one of home, public and thread, and a context Mastodon has not is refused."""
    if not isinstance(value, list) or not value:
        raise Refused('Validation failed: context is a list')
    if any(context not in (*CONTEXTS, *UNKEPT_CONTEXTS) for context in value):
        raise Refused('Validation failed: a context is home, notifications, public, thread or account')
    if not any(context in CONTEXTS for context in value):
        raise Refused('Validation failed: this site filters home, public and thread only')
    return {column: name in value for name, column in CONTEXTS.items()}


def _expiry(value):
    """expires_in (seconds) as the day the filter ends; None or '' for never."""
    if value in (None, ''):
        return None
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        raise Refused('Validation failed: expires_in is a number of seconds') from None
    if seconds <= 0:
        raise Refused('Validation failed: expires_in is a number of seconds')
    return date.today() + timedelta(days=math.ceil(seconds / 86400))


def _keyword(value, whole_word=None, before: str | None = None) -> str:
    """One keyword, refused when blank or of more than one line, as a filter keeps one on each line. It matches as
    `whole_word` says; when that is not given, as the keyword it replaces (`before`) did, else as a whole word, as
    Mastodon's do."""
    keyword = str(value or '').strip()
    if not keyword or '\n' in keyword:
        raise Refused('Validation failed: a keyword is one line of text')
    if whole_word in (None, ''):
        anywhere = isinstance(before, AnywhereKeyword)
    else:
        anywhere = str(whole_word).lower() in ('false', 'f', '0', 'off')
    return AnywhereKeyword(keyword) if anywhere else keyword


def _keep(row: Filter, keywords: list[str]):
    """Sets the filter's keywords, refused beyond MAX_KEYWORDS characters in all."""
    if len('\n'.join(keywords)) > MAX_KEYWORDS:
        raise Refused(f'Validation failed: a filter holds {MAX_KEYWORDS} characters of keywords')
    row.set_keywords(keywords)


def _saved():
    """Committed, and the person's filter memos cleared, as the web's filter page clears them."""
    db.session.commit()
    user = g.oauth_user
    for memo in (user_filters_home, user_filters_posts, user_filters_replies):
        cache.delete_memoized(memo, user.id)
    cache.delete_memoized(filtered_out_communities, user)


def _keyword_id(row: Filter, line: int) -> str:
    """The id of the filter's keyword on `line`."""
    return str(row.id * KEYWORD_SLOTS + line)


def _context(row: Filter) -> list[str]:
    """The filter's contexts, by Mastodon's names."""
    return [name for name, column in CONTEXTS.items() if getattr(row, column)]


def _expires_at(row: Filter):
    """When the filter ends, as an ISO time, or None."""
    return f'{row.expire_after.isoformat()}T00:00:00.000Z' if row.expire_after else None


def _keyword_entity(row: Filter, line: int, keyword: str) -> dict:
    """Mastodon's FilterKeyword."""
    return {'id': _keyword_id(row, line), 'keyword': keyword,
            'whole_word': not isinstance(keyword, AnywhereKeyword)}


def _v2(row: Filter) -> dict:
    """Mastodon's Filter (v2)."""
    return {'id': str(row.id), 'title': row.title or '', 'context': _context(row), 'expires_at': _expires_at(row),
            'filter_action': 'hide' if row.hide_type == 1 else 'warn',
            'keywords': [_keyword_entity(row, line, keyword) for line, keyword in enumerate(row.keyword_list(), 1)],
            'statuses': []}


def _v1(row: Filter, line: int, keyword: str) -> dict:
    """Mastodon's V1::Filter of one keyword."""
    return {'id': _keyword_id(row, line), 'phrase': keyword, 'context': _context(row),
            'expires_at': _expires_at(row), 'irreversible': row.hide_type == 1,
            'whole_word': not isinstance(keyword, AnywhereKeyword)}


def active_filters(user_id: int) -> list[Filter]:
    """The person's filters in force today (one whose last day has passed is not)."""
    return Filter.query.filter(Filter.user_id == user_id, or_(Filter.expire_after.is_(None),
                                                              Filter.expire_after >= date.today())) \
        .order_by(Filter.id).all()


def filter_results(filters: list[Filter], text: str) -> list[dict]:
    """Mastodon's `filtered` of a status whose text is `text`: a FilterResult for each filter with a keyword in it
    (as the website matches them), naming the keywords matched. Every context's filters: the app keeps those
    of the timeline it shows, as Mastodon's apps do."""
    results = []
    for row in filters:
        matched = [keyword for keyword in row.keyword_list() if keyword_in_text(keyword, text)]
        if matched:
            results.append({'filter': _v2(row), 'keyword_matches': matched, 'status_matches': []})
    return results


def _mine():
    """The person's filters, expired ones included."""
    return Filter.query.filter_by(user_id=g.oauth_user.id).order_by(Filter.id)


def _filter(raw) -> Filter | None:
    """The person's filter an id names, or None."""
    raw = str(raw)
    if not raw.isdigit() or int(raw) > _PG_BIGINT_MAX // KEYWORD_SLOTS:
        return None
    return _mine().filter(Filter.id == int(raw)).first()


def _keyword_of(raw) -> tuple[Filter, int] | None:
    """The filter and line a keyword id names, when it is the person's and the line is there."""
    raw = str(raw)
    if not raw.isdigit() or int(raw) > _PG_BIGINT_MAX:
        return None
    row = _filter(int(raw) // KEYWORD_SLOTS)
    line = int(raw) % KEYWORD_SLOTS
    if row is None or not 1 <= line <= len(row.keyword_list()):
        return None
    return row, line


def _not_found():
    """Mastodon's 404 answer."""
    return jsonify({'error': 'Record not found'}), 404


def _answer(build):
    """`build()`'s answer, or a refusal as Mastodon's 422."""
    try:
        return build()
    except Refused as refusal:
        db.session.rollback()
        return jsonify({'error': str(refusal)}), 422


def _apply(row: Filter, fields: dict, creating: bool):
    """Sets the filter's fields from a v2 request, everything when creating and only what is given when not. Raises
    Refused; the caller rolls back and commits."""
    if creating or 'title' in fields:
        row.title = _title(fields.get('title'))
    if creating or 'context' in fields:
        for column, on in _contexts(fields.get('context')).items():
            setattr(row, column, on)
    if 'filter_action' in fields or creating:
        action = fields.get('filter_action') or 'warn'
        if action not in ACTIONS:
            raise Refused('Validation failed: filter_action is warn, blur or hide')
        row.hide_type = ACTIONS[action]
    if 'expires_in' in fields:
        row.expire_after = _expiry(fields.get('expires_in'))
    attributes = fields.get('keywords_attributes', [])
    if not isinstance(attributes, list) or not all(isinstance(item, dict) for item in attributes):
        raise Refused('Validation failed: keywords_attributes is a list')
    keywords = [] if creating else row.keyword_list()
    destroyed, changed = set(), {}
    for item in attributes:
        if item.get('id') not in (None, ''):
            found = _keyword_of(item['id']) if not creating else None
            if found is None or found[0].id != row.id:
                raise Refused('Validation failed: a keyword is not this filter\'s')
            if str(item.get('_destroy')).lower() in ('true', '1'):
                destroyed.add(found[1])
            else:
                before = changed.get(found[1], keywords[found[1] - 1])
                changed[found[1]] = _keyword(item.get('keyword', before), item.get('whole_word'), before)
        else:
            keywords.append(_keyword(item.get('keyword'), item.get('whole_word')))
    kept = [changed.get(line, keyword) for line, keyword in enumerate(keywords, 1) if line not in destroyed]
    _keep(row, kept)


@bp.route('/api/v2/filters')
@require_oauth('read:filters')
def filters_v2():
    """The person's filters."""
    return jsonify([_v2(row) for row in _mine()])


@bp.route('/api/v2/filters/<filter_id>')
@require_oauth('read:filters')
def filter_v2(filter_id):
    """One filter."""
    row = _filter(filter_id)
    return jsonify(_v2(row)) if row else _not_found()


@bp.route('/api/v2/filters', methods=['POST'])
@require_oauth('write:filters')
def create_filter_v2():
    """A new filter with its keywords."""
    def build():
        row = Filter(user_id=g.oauth_user.id, keywords='')
        _apply(row, _fields(), creating=True)
        db.session.add(row)
        _saved()
        return jsonify(_v2(row))
    return _answer(build)


@bp.route('/api/v2/filters/<filter_id>', methods=['PUT'])
@require_oauth('write:filters')
def update_filter_v2(filter_id):
    """Changes a filter, and adds, changes or removes keywords of it."""
    row = _filter(filter_id)
    if row is None:
        return _not_found()

    def build():
        _apply(row, _fields(), creating=False)
        _saved()
        return jsonify(_v2(row))
    return _answer(build)


@bp.route('/api/v2/filters/<filter_id>', methods=['DELETE'])
@require_oauth('write:filters')
def delete_filter_v2(filter_id):
    """Deletes a filter."""
    row = _filter(filter_id)
    if row is None:
        return _not_found()
    db.session.delete(row)
    _saved()
    return jsonify({})


@bp.route('/api/v2/filters/<filter_id>/keywords')
@require_oauth('read:filters')
def filter_keywords(filter_id):
    """A filter's keywords."""
    row = _filter(filter_id)
    if row is None:
        return _not_found()
    return jsonify([_keyword_entity(row, line, keyword) for line, keyword in enumerate(row.keyword_list(), 1)])


@bp.route('/api/v2/filters/<filter_id>/keywords', methods=['POST'])
@require_oauth('write:filters')
def add_filter_keyword(filter_id):
    """Adds a keyword to a filter."""
    row = _filter(filter_id)
    if row is None:
        return _not_found()

    def build():
        fields = _fields()
        keywords = [*row.keyword_list(), _keyword(fields.get('keyword'), fields.get('whole_word'))]
        _keep(row, keywords)
        _saved()
        return jsonify(_keyword_entity(row, len(keywords), keywords[-1]))
    return _answer(build)


@bp.route('/api/v2/filters/keywords/<keyword_id>')
@require_oauth('read:filters')
def filter_keyword(keyword_id):
    """One keyword."""
    found = _keyword_of(keyword_id)
    if found is None:
        return _not_found()
    row, line = found
    return jsonify(_keyword_entity(row, line, row.keyword_list()[line - 1]))


@bp.route('/api/v2/filters/keywords/<keyword_id>', methods=['PUT'])
@require_oauth('write:filters')
def update_filter_keyword(keyword_id):
    """Changes a keyword."""
    found = _keyword_of(keyword_id)
    if found is None:
        return _not_found()
    row, line = found

    def build():
        fields, keywords = _fields(), row.keyword_list()
        before = keywords[line - 1]
        keywords[line - 1] = _keyword(fields.get('keyword', before), fields.get('whole_word'), before)
        _keep(row, keywords)
        _saved()
        return jsonify(_keyword_entity(row, line, keywords[line - 1]))
    return _answer(build)


@bp.route('/api/v2/filters/keywords/<keyword_id>', methods=['DELETE'])
@require_oauth('write:filters')
def delete_filter_keyword(keyword_id):
    """Removes a keyword. Those after it move up a line, so their ids change."""
    found = _keyword_of(keyword_id)
    if found is None:
        return _not_found()
    row, line = found
    keywords = row.keyword_list()
    del keywords[line - 1]
    _keep(row, keywords)
    _saved()
    return jsonify({})


def _v1_apply(row: Filter, fields: dict, creating: bool, line: int | None = None):
    """Sets the filter's fields from a v1 request. When not creating, `line` is the keyword the request changes; the
    context, expiry and action are the whole filter's."""
    if creating or 'context' in fields:
        for column, on in _contexts(fields.get('context')).items():
            setattr(row, column, on)
    if creating or 'irreversible' in fields:
        row.hide_type = 1 if str(fields.get('irreversible')).lower() in ('true', '1') else 0
    if 'expires_in' in fields:
        row.expire_after = _expiry(fields.get('expires_in'))
    if creating or 'phrase' in fields or 'whole_word' in fields:
        before = None if creating else row.keyword_list()[line - 1]
        phrase = _keyword(fields.get('phrase', before), fields.get('whole_word'), before)
        if creating:
            row.title = phrase[:TITLE_LENGTH[1]].ljust(TITLE_LENGTH[0], '.')
            _keep(row, [phrase])
        else:
            keywords = row.keyword_list()
            keywords[line - 1] = phrase
            _keep(row, keywords)


@bp.route('/api/v1/filters')
@require_oauth('read:filters')
def filters_v1():
    """Every keyword of the person's filters, as a v1 filter each."""
    return jsonify([_v1(row, line, keyword) for row in _mine() for line, keyword in enumerate(row.keyword_list(), 1)])


@bp.route('/api/v1/filters/<keyword_id>')
@require_oauth('read:filters')
def filter_v1(keyword_id):
    """One of them."""
    found = _keyword_of(keyword_id)
    if found is None:
        return _not_found()
    row, line = found
    return jsonify(_v1(row, line, row.keyword_list()[line - 1]))


@bp.route('/api/v1/filters', methods=['POST'])
@require_oauth('write:filters')
def create_filter_v1():
    """A new filter of one keyword."""
    def build():
        row = Filter(user_id=g.oauth_user.id, keywords='')
        _v1_apply(row, _fields(), creating=True)
        db.session.add(row)
        _saved()
        return jsonify(_v1(row, 1, row.keyword_list()[0]))
    return _answer(build)


@bp.route('/api/v1/filters/<keyword_id>', methods=['PUT'])
@require_oauth('write:filters')
def update_filter_v1(keyword_id):
    """Changes one keyword and its filter."""
    found = _keyword_of(keyword_id)
    if found is None:
        return _not_found()
    row, line = found

    def build():
        _v1_apply(row, _fields(), creating=False, line=line)
        _saved()
        return jsonify(_v1(row, line, row.keyword_list()[line - 1]))
    return _answer(build)


@bp.route('/api/v1/filters/<keyword_id>', methods=['DELETE'])
@require_oauth('write:filters')
def delete_filter_v1(keyword_id):
    """One keyword of its filter; the filter itself once it has none left."""
    found = _keyword_of(keyword_id)
    if found is None:
        return _not_found()
    row, line = found
    keywords = row.keyword_list()
    del keywords[line - 1]
    if keywords:
        _keep(row, keywords)
    else:
        db.session.delete(row)
    _saved()
    return jsonify({})
