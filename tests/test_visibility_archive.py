"""An archived thread stores a stub, not the content, of a reply that is not for everyone."""
import glob
import gzip
import os

import meteorjson as orjson
import pytest

from app import db
from app.post.util import convert_archived_replies_to_tree, post_replies
from app.shared.archive import archive_post
from app.visibility import RestrictedReply
from tests.factories import bearer, make_post, make_post_reply
from tests.test_visibility_single_object import client_as
from tests.test_visibility_reply_tree import _find

ARCHIVED_DIR = 'app/static/media/archived'
SECRET = 'secret reply'


@pytest.fixture
def archived(app, visibility_single_object_world):
    """The public post archived, with a followers-only reply, its public child, a direct reply and an unlisted one."""
    w = visibility_single_object_world
    written = set(glob.glob(f'{ARCHIVED_DIR}/*'))
    w.reply_id, w.child_id = w.reply.id, w.public_child.id  # the rows are deleted by archiving
    # the factory leaves path empty; a real reply gets it from new_reply
    w.reply.path = [0, w.reply_id]
    w.public_child.path = [0, w.reply_id, w.child_id]
    # a direct reply (never shown) and an unlisted one (open, so it keeps its body), both top level
    direct = make_post_reply(w.public_post, w.author, 'direct secret')
    direct.visibility = 'direct'
    unlisted = make_post_reply(w.public_post, w.author, 'unlisted words')
    unlisted.visibility = 'unlisted'
    db.session.commit()
    direct.path, unlisted.path = [0, direct.id], [0, unlisted.id]
    w.direct_id, w.unlisted_id = direct.id, unlisted.id
    w.public_post.reply_count = 4
    db.session.commit()
    archive_post(w.public_post.id, None)
    db.session.expire_all()
    w.archive_path = f'{ARCHIVED_DIR}/post_{w.public_post.id}.json.gz'
    yield w
    for path in set(glob.glob(f'{ARCHIVED_DIR}/*')) - written:
        if os.path.isfile(path):
            os.unlink(path)


def archive_json(w):
    with gzip.open(w.archive_path, 'rb') as handle:
        return orjson.loads(handle.read())


def stored(tree, reply_id):
    """The entry of `reply_id` anywhere in the archived reply tree."""
    for entry in tree:
        if entry['id'] == reply_id:
            return entry
        found = stored(entry['replies'], reply_id)
        if found:
            return found
    return None


def test_archive_json_holds_only_a_stub_for_the_followers_reply(archived):
    w = archived
    data = archive_json(w)
    entry = stored(data['replies'], w.reply_id)
    assert set(entry) == {'id', 'parent_id', 'depth', 'post_id', 'visibility', 'path', 'replies'}
    assert entry['visibility'] == 'followers'
    assert entry['post_id'] == w.public_post.id
    assert entry['path'][-1] == w.reply_id
    assert SECRET not in orjson.dumps(data).decode()
    assert stored(entry['replies'], w.child_id)['body'] == 'public child'


def test_public_entries_record_their_visibility(archived):
    child = stored(archive_json(archived)['replies'], archived.child_id)
    assert child['visibility'] == 'public'


def test_convert_returns_a_restricted_reply_for_the_stub(archived):
    w = archived
    tree = convert_archived_replies_to_tree(archive_json(w)['replies'], w.public_post)
    entry = next(e for e in tree if e['comment'].id == w.reply_id)
    assert isinstance(entry['comment'], RestrictedReply)
    assert entry['restricted'] is True
    assert entry['comment'].path[-1] == w.reply_id
    assert entry['comment'].post_id == w.public_post.id
    child = entry['replies'][0]['comment']
    assert child.body == 'public child' and child.visibility == 'public'


@pytest.mark.parametrize('who', ['stranger', 'follower'])
def test_archived_post_page_renders_the_placeholder(app, archived, visibility_reply_tree_csrf_on, who):
    """Archives store no body, so even a follower gets the placeholder."""
    w = archived
    html = client_as(app, getattr(w, who)).get(f'/post/{w.public_post.id}').get_data(as_text=True)
    assert SECRET not in html
    assert 'Visible to followers only' in html
    assert 'public child' in html


def test_archived_post_replies_marks_follower_view_restricted(app, archived):
    w = archived
    tree = post_replies(w.public_post, 'new', w.follower)
    assert isinstance(next(e for e in tree if e['comment'].id == w.reply_id)['comment'], RestrictedReply)


def test_api_replies_on_an_archived_post_return_the_nested_stub(app, archived):
    w = archived
    response = app.test_client().get('/api/alpha/post/replies', query_string={'post_id': w.public_post.id},
                                     headers={'Authorization': bearer(w.stranger)})
    assert response.status_code == 200
    stub = _find(response.json['comments'], w.reply_id)
    assert stub['visibility'] == 'followers'
    assert stub['comment']['body'] is None and stub['creator']['id'] == 0 and not stub['creator']['user_name']
    assert stub['replies'][0]['comment']['body'] == 'public child'
    assert SECRET not in response.get_data(as_text=True)


def test_a_direct_reply_is_stored_as_a_stub_and_an_unlisted_reply_keeps_its_body(archived):
    w = archived
    data = archive_json(w)
    direct = stored(data['replies'], w.direct_id)
    assert set(direct) == {'id', 'parent_id', 'depth', 'post_id', 'visibility', 'path', 'replies'}
    assert direct['visibility'] == 'direct'
    assert 'direct secret' not in orjson.dumps(data).decode()
    unlisted = stored(data['replies'], w.unlisted_id)
    assert unlisted['body'] == 'unlisted words' and unlisted['visibility'] == 'unlisted'


def test_the_direct_stub_renders_as_a_placeholder_and_the_unlisted_reply_as_itself(app, archived):
    w = archived
    tree = post_replies(w.public_post, 'new', w.follower)
    by_id = {e['comment'].id: e['comment'] for e in tree}
    assert isinstance(by_id[w.direct_id], RestrictedReply)
    assert not isinstance(by_id[w.unlisted_id], RestrictedReply) and by_id[w.unlisted_id].body == 'unlisted words'


@pytest.mark.parametrize('visibility', ['followers', 'direct'])
def test_a_post_that_is_not_public_is_not_archived(app, visibility_single_object_world, visibility):
    """The archive is a public file with a guessable name; the post's text is not for everyone."""
    post = visibility_single_object_world.post
    post.visibility, post.body = visibility, 'followers only words ' * 20   # long enough to be archived
    db.session.commit()
    before = set(glob.glob(f'{ARCHIVED_DIR}/*'))
    archive_post(post.id, None)
    db.session.expire_all()
    assert set(glob.glob(f'{ARCHIVED_DIR}/*')) == before
    assert post.archived is None
    assert post.body.startswith('followers only words')


def test_an_unlisted_post_is_archived(archived):
    """Unlisted is open to anyone with the link, as it was before."""
    post = make_post(archived.community, archived.author, 'https://m.example/s/unlisted')
    post.visibility, post.body = 'unlisted', 'unlisted words ' * 30
    db.session.commit()
    archive_post(post.id, None)
    db.session.expire_all()
    assert post.archived == f'{ARCHIVED_DIR}/post_{post.id}.json.gz'
