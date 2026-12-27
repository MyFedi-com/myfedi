"""Deprecated API calls stay out of app/ and tests/: `datetime.utcnow()` and SQLAlchemy's legacy `Query.get()`. Raising
the ceiling or adding an exemption to make a run pass defeats the point. Also: the guards that skip a follower with no
remote user id stay.

Counted by reading the source rather than by catching warnings, because a deprecated call on a line no test reaches
still ships.
"""
import ast
import re
from functools import lru_cache
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


# This file holds both patterns itself, so it is left out of its own scan.
SELF = 'tests/test_no_deprecated_apis.py'


@lru_cache(maxsize=None)
def _sources(*roots):
    """(path, text) of every Python file under `roots`. Cached, because several tests walk the same trees and the source
    does not change during a run.
    """
    found = []
    for root in roots:
        for path in sorted((ROOT / root).rglob('*.py')):
            if '__pycache__' in path.parts:
                continue
            if path.relative_to(ROOT).as_posix() == SELF:
                continue
            found.append((path, path.read_text()))
    return tuple(found)


def _count(pattern, *roots, skip=()):
    """`path:line` for each line under `roots` that matches `pattern`, comments included; paths in `skip` are left out.
    """
    hits = []
    for path, text in _sources(*roots):
        relative = path.relative_to(ROOT).as_posix()
        if relative in skip:
            continue
        for number, line in enumerate(text.splitlines(), start=1):
            if pattern.search(line):
                hits.append(f'{relative}:{number}')
    return hits


# Deprecated since Python 3.12. The replacement is app.models.utcnow(), which returns the same naive UTC.
# datetime.now(UTC) is no drop-in: it is aware, and cannot be compared with the naive datetimes in the database.
UTCNOW = re.compile(r'\bdatetime\.utcnow\(\)')

# A generic NNTP implementation with no app imports, which should not be coupled to app.models for this.
UTCNOW_EXEMPT = {'app/nntp/nntpserver.py'}

# SQLAlchemy's legacy Query.get(), and Flask-SQLAlchemy's get_or_404, which calls it. Counted from the AST, not by a
# regex, because comments and docstrings still mention the old API.
LEGACY_GET_CEILING = 0

# Only this file, because it quotes the old API in its own messages.
LEGACY_EXEMPT = {'tests/test_no_deprecated_apis.py'}


def _legacy_calls(path, text):
    """Every live `X.query.get(...)`, `X.query.get_or_404(...)` and
    `<session>.query(X).get(...)` in one file, as `path:lineno`.
    """
    # Both shapes contain `.query`, so a file without it need not be parsed. This only saves time.
    if '.query' not in text:
        return []

    found = []
    for node in ast.walk(ast.parse(text)):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        func = node.func
        if func.attr not in ('get', 'get_or_404'):
            continue
        owner = func.value
        if (isinstance(owner, ast.Attribute) and owner.attr == 'query'
                and isinstance(owner.value, ast.Name)
                and owner.value.id[:1].isupper()):
            found.append(node.lineno)
        elif (isinstance(owner, ast.Call)
              and isinstance(owner.func, ast.Attribute)
              and owner.func.attr == 'query' and len(owner.args) == 1
              and isinstance(owner.args[0], ast.Name)):
            found.append(node.lineno)
    return found


def test_no_new_uses_of_deprecated_utcnow():
    """Each exemption is named, so adding one is a visible change."""
    hits = _count(UTCNOW, 'app', 'tests', skip=UTCNOW_EXEMPT)

    assert hits == [], (
        f'datetime.utcnow() is deprecated; use app.models.utcnow(), which '
        f'returns the same naive UTC value. Found: {hits}')


def test_the_nntp_exemption_is_still_the_only_one():
    """If the exempt call is fixed, this fails and the exemption comes off."""
    hits = _count(UTCNOW, 'app', 'tests')

    assert sorted(hit.rsplit(':', 1)[0] for hit in hits) == ['app/nntp/nntpserver.py']


def test_no_legacy_query_get_calls_remain():
    """Use `db.session.get(X, id)`, with `or abort(404)` where get_or_404 was meant."""
    hits = []
    for path, text in _sources('app', 'tests'):
        relative = path.relative_to(ROOT).as_posix()
        if relative in LEGACY_EXEMPT:
            continue
        hits += [f'{relative}:{line}' for line in _legacy_calls(path, text)]

    assert len(hits) <= LEGACY_GET_CEILING, (
        f'legacy Query.get() is back at {len(hits)} site(s): {hits[:10]}. '
        f'Use db.session.get(Model, id), or '
        f'db.session.get(Model, id) or abort(404) in place of get_or_404.')


@pytest.mark.parametrize('module, line', [
    ('app/shared/tasks/deletes.py', 'if follower.remote_user_id else None'),
    ('app/shared/tasks/pages.py', 'if follower.remote_user_id else None'),
])
def test_the_null_follower_guards_are_still_there(module, line):
    """SQLAlchemy warns that a primary key of all NULLs "MAY RAISE AN ERROR in a future release", and the followers'
    column is nullable. Both loops over followers skip a NULL on purpose.
    """
    assert line in (ROOT / module).read_text()
