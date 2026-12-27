"""`Post.visibility` alone decides which lists a post is in. `Post.private` is upstream's column: rows stored before it
went out of use may still hold True, and that must change nothing.

A direct post never reaches `new_post()`, because `create_post()` refuses it first (tests/test_visibility_ingest.py).
"""

import ast
import inspect
import pathlib
import re

import pytest

from app.activitypub.util import create_post
from tests.factories import make_community, make_instance, make_site, make_user
from tests.app_source import app_trees

PUBLIC = 'https://www.w3.org/ns/activitystreams#Public'
FOLLOWERS = 'https://m.example/users/alice/followers'


@pytest.fixture
def ingest(db_session):
    """An author and a community, plus the Site row that ingesting a post needs."""
    author = make_user(make_instance('m.example'), 'alice')
    community = make_community()
    make_site()
    return author, community


def create_activity(obj_extra, activity_to=None, activity_cc=None):
    """A Create wrapping a public object. Leave out the activity's addressing for the shape that
    `create_resolved_object` builds for boosts and resolved URIs.
    """
    activity = {
        'id': 'https://m.example/users/alice/statuses/1/activity',
        'type': 'Create',
        'object': {
            'id': 'https://m.example/users/alice/statuses/1',
            'type': 'Note',
            'content': '<p>hello world, at some length so a title can be derived</p>',
            'attributedTo': 'https://m.example/users/alice',
            'to': [PUBLIC],
            'cc': [FOLLOWERS],
            **obj_extra,
        },
    }
    if activity_to is not None:
        activity['to'] = activity_to
    if activity_cc is not None:
        activity['cc'] = activity_cc
    return activity


@pytest.mark.parametrize('activity_to', [None, [PUBLIC], ['as:Public']])
def test_a_public_note_is_stored_public_whatever_its_wrapper_says(ingest, activity_to):
    """The object's own addressing counts. A wrapper made for a boost or a looked-up link may have none."""
    author, community = ingest

    post = create_post(False, community, create_activity({}, activity_to=activity_to), author)

    assert (post.microblog, post.visibility, post.private) == (True, 'public', False)


def test_a_titled_post_is_no_microblog(ingest):
    author, community = ingest

    post = create_post(False, community, create_activity({'name': 'A titled article'}), author)

    assert (post.microblog, post.visibility, post.private) == (False, 'public', False)


def test_the_app_reads_no_post_private():
    """A filter on it would hide public microblogs again."""
    readers = [f'{path}:{node.lineno}' for path, _source, tree in app_trees() for node in ast.walk(tree)
               if isinstance(node, ast.Attribute) and node.attr == 'private'
               and getattr(node.value, 'id', None) in ('Post', 'PostReply', 'post', 'post_reply', 'reply')]
    in_sql = [str(path) for path, source, _tree in app_trees() if re.search(r'\bpr?\.private\b', source)]

    assert readers == [] and in_sql == []


def test_post_new_is_reached_only_through_create_post():
    """`create_post` refuses followers-only and direct objects before it calls `new_post`. That keeps them out of the
    database only while it is the sole caller, and nothing else in the suite would notice a second one.
    """
    create_post_file = pathlib.Path(create_post.__code__.co_filename)
    body, first_line = inspect.getsourcelines(create_post)
    create_post_lines = range(first_line, first_line + len(body))

    # Parsed, not grepped: `new_post()` also appears in comments and docstrings.
    callers = []
    for path, _source, tree in app_trees():
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and 'new_post' in (getattr(node.func, 'id', None),
                                                             getattr(node.func, 'attr', None)):
                callers.append((path, node.lineno))

    assert len(callers) == 1, f'expected one new_post() call site in app/, found {callers}'
    path, lineno = callers[0]
    assert path == create_post_file and lineno in create_post_lines, (
        f'new_post() is called from {path}:{lineno}, which is outside create_post(). '
        'Any caller must perform the same activitypub_visibility refusal create_post '
        'does before calling new_post.'
    )


def test_the_visibility_refusal_still_guards_create_post():
    """The refusal that the test above relies on is in create_post's own body, before the call."""
    source = inspect.getsource(create_post)
    normalized = re.sub(r'\s+', ' ', source)

    assert 'activitypub_visibility(request_json.get(\'object\'))' in normalized
    assert "if visibility == 'direct'" in normalized
    assert normalized.index("if visibility == 'direct'") < normalized.index('new_post(')
