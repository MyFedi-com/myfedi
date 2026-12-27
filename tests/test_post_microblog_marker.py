"""`Post.microblog` is the one mark of a microblog, and `Post.visibility` the one word on who may see a post.

`Post.private`, upstream's, was read as a second mark of a microblog and worked out from a second reading of the
audience (the delivering activity's `to` and `cc`). An ordinary public Note came out `private=False`, so the filters that
keep microblogs out of the home feeds, search, tags, domains and server pages let it through. The column stays in the
table, and nothing reads or writes it.

A post becomes a row only through `create_post()`, which refuses direct ones.
"""

import ast
import inspect
import pathlib
import re

import pytest

from app.activitypub.util import create_post
from tests.factories import (feed_ids, make_community, make_community_member, make_feed_viewer, make_follow,
                             make_instance, make_post, make_site, make_user)
from tests.app_source import app_trees

PUBLIC = 'https://www.w3.org/ns/activitystreams#Public'
FOLLOWERS = 'https://m.example/users/alice/followers'


@pytest.fixture
def ingest(db_session):
    """An author, a community and the Site row new_post() -> blocked_phrases() needs."""
    author = make_user(make_instance('m.example'), 'alice')
    community = make_community()
    make_site()
    return author, community


def create_activity(obj_extra, activity_to=None, activity_cc=None):
    """A Create wrapping a public Note, the activity itself addressed only when asked to be."""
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


def test_a_titled_post_is_no_microblog(ingest):
    author, community = ingest

    post = create_post(False, community, create_activity({'name': 'A titled article'}), author)

    assert (post.microblog, post.visibility) == (False, 'public')


@pytest.mark.parametrize('activity_to, activity_cc', [
    (None, None), ([PUBLIC], None), (['as:Public'], None), ([FOLLOWERS], [PUBLIC])])
def test_a_note_stays_out_of_a_subscribers_feed_however_it_was_delivered(app, ingest, activity_to, activity_cc):
    """A microblog reaches a home feed through a follow of its author or booster, never through a community joined."""
    author, community = ingest
    viewer = make_feed_viewer(None, 'subscriber', local=True)
    make_community_member(viewer, community)
    article = make_post(community, author, 'https://m.example/articles/1', title='an article')

    note = create_post(False, community, create_activity({}, activity_to, activity_cc), author)

    assert (note.microblog, note.visibility) == (True, 'public')
    assert feed_ids(app, viewer, [community.id], include_following=True) == [article.id]
    make_follow(viewer, author)
    assert set(feed_ids(app, viewer, [community.id], include_following=True)) == {article.id, note.id}


def test_nothing_reads_or_writes_the_old_private_column():
    """Code merged from upstream filters on `Post.private`, which marks nothing here: `microblog` is what it means."""
    found = []
    for path, _source, tree in app_trees():
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == 'private' and \
                    getattr(node.value, 'id', None) in ('Post', 'PostReply', 'post', 'post_reply', 'reply'):
                found.append(f'{path}:{node.lineno}')
            if isinstance(node, ast.Call) and getattr(node.func, 'id', None) in ('Post', 'PostReply') and \
                    any(keyword.arg == 'private' for keyword in node.keywords):
                found.append(f'{path}:{node.lineno}')
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and \
                    re.search(r'\b(p|pr|post|post_reply)\.private is\b', node.value):
                found.append(f'{path}:{node.lineno}')
    assert found == []


def test_post_new_is_reached_only_through_create_post():
    """A source scan, because the safety argument is about paths, not one call.

    `create_post` refuses followers-only and direct objects before calling
    `new_post` (tests/test_visibility_ingest.py). That refusal is what keeps
    non-public content out of the database, and it only covers everything for as
    long as `create_post` is the sole route to `new_post`. A new caller elsewhere in
    app/ would reintroduce exactly the exposure the removed listing filters were
    wrongly credited with preventing, and nothing else in the suite would notice.
    """
    create_post_file = pathlib.Path(create_post.__code__.co_filename)
    body, first_line = inspect.getsourcelines(create_post)
    create_post_lines = range(first_line, first_line + len(body))

    # Parsed, not grepped: `new_post()` appears in prose in three docstrings and
    # comments (app/activitypub/util.py's activitypub_visibility, app/models.py's
    # ScheduledPost), and a scan that counted those could never reach 1.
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
    """The refusal named above is still in create_post's own body, not merely nearby."""
    source = inspect.getsource(create_post)
    normalized = re.sub(r'\s+', ' ', source)

    assert 'activitypub_visibility(request_json.get(\'object\'))' in normalized
    assert "if visibility == 'direct'" in normalized
    assert normalized.index("if visibility == 'direct'") < normalized.index('new_post(')
