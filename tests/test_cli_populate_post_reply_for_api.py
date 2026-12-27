"""`flask populate_post_reply_for_api` (app/cli.py), the one-off backfill of PostReply.path, child_count and root_id
for replies stored before those columns existed. Each must match what new_reply stores: path is [0, top-level id, ...,
own id], root_id is the top-level reply's id, and child_count counts every descendant.
"""
import pytest

from app import cli, db
from app.models import PostReply
from tests.factories import make_community, make_instance, make_post, make_post_reply, make_user


@pytest.fixture
def thread(app, db_session):
    """A top-level reply with a child and a grandchild, and another top-level reply, their three columns blank or
    wrong.
    """
    instance = make_instance('test.piefed.local', software='piefed')
    user = make_user(instance, 'founder', local=True)
    post = make_post(make_community('general'), user, None)
    top = make_post_reply(post, user, body='top')
    child = make_post_reply(post, user, body='child')
    child.parent_id = top.id
    grandchild = make_post_reply(post, user, body='grandchild')
    grandchild.parent_id = child.id
    other = make_post_reply(post, user, body='another top-level reply')
    for reply in (top, child, grandchild, other):
        reply.path, reply.root_id, reply.child_count = None, None, 99
    db.session.commit()
    cli.register(app)
    return top, child, grandchild, other


def test_paths_child_counts_and_roots_match_what_a_new_reply_stores(app, thread):
    top, child, grandchild, other = thread

    result = app.test_cli_runner().invoke(args=['populate_post_reply_for_api'])

    assert result.exception is None, result.exception
    db.session.expire_all()
    rows = {reply.id: db.session.get(PostReply, reply.id) for reply in thread}
    assert rows[top.id].path == [0, top.id]
    assert rows[child.id].path == [0, top.id, child.id]
    assert rows[grandchild.id].path == [0, top.id, child.id, grandchild.id]
    assert [rows[r.id].child_count for r in thread] == [2, 1, 0, 0]
    assert [rows[r.id].root_id for r in thread] == [top.id, top.id, top.id, other.id]
