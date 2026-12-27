"""What `Post.private` means: it marks a microblog, and says nothing about who may read the post.

Listings and feeds rely on this, because they don't filter on the column. `new_post()` sets it only for a titleless
object, and it follows the addressing of the delivering activity, not of the object: a public post in a wrapper with no
addressing comes out private. Posts that are not public never reach `new_post()`, because `create_post()` refuses them
first (tests/test_visibility_ingest.py).

`PostReply.private` is a different column with a different meaning; nothing here applies to it.
"""

import ast
import inspect
import pathlib
import re

import pytest

from app.activitypub.util import create_post
from app.models import Post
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


def test_a_titled_post_is_never_private(ingest):
    author, community = ingest

    post = create_post(False, community, create_activity({'name': 'A titled article'}), author)

    assert post is not None
    assert post.private is False
    assert post.microblog is False


def test_a_titleless_post_is_stored_private_and_microblog(ingest):
    author, community = ingest

    post = create_post(False, community, create_activity({}), author)

    assert post is not None
    assert post.private is True
    assert post.microblog is True


def test_activity_level_public_addressing_clears_the_flag_on_the_same_object(ingest):
    """The object and its audience are the same as above; only the wrapper differs, and the flag flips. That is why
    `private` can't be used as a privacy signal.
    """
    author, community = ingest

    post = create_post(False, community, create_activity({}, activity_to=[PUBLIC]), author)

    assert post is not None
    assert post.private is False
    assert post.microblog is True


def test_every_stored_private_post_is_a_microblog(ingest):
    author, community = ingest
    for i, obj_extra in enumerate([{}, {'name': 'titled one'}, {}, {'name': 'titled two'}]):
        activity = create_activity(obj_extra)
        activity['id'] = f'https://m.example/users/alice/statuses/{i}/activity'
        activity['object']['id'] = f'https://m.example/users/alice/statuses/{i}'
        create_post(False, community, activity, author)

    assert Post.query.count() == 4
    assert Post.query.filter(Post.private == True).count() == 2  # noqa: E712 - SQLAlchemy column comparison
    assert Post.query.filter(Post.private == True, Post.microblog == False).count() == 0  # noqa: E712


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
