"""Archiving an old post (`archive_post` in app/shared/archive.py), and what that takes out of the database.

It moves the body and the replies into a gzipped JSON file, nulls the post's body columns, records an
`ArchivedPostReply` for each reply, deletes the replies nobody bookmarked and removes the post's generated images. The
post's text then lives only in the file, so the tests look at both sides. `env` deletes the archives a test wrote.
"""
import glob
import gzip
import os

import meteorjson as orjson
import pytest
from flask import current_app, g

from app import db
from app.models import (ArchivedPostReply, File, Post, PostReply,
                        PostReplyBookmark, Site)
from app.shared.archive import archive_post
from tests.factories import (make_community, make_community_member, make_post,
                             make_post_reply, make_user)

ARCHIVED_DIR = 'app/static/media/archived'


@pytest.fixture
def env(app, api_baseline):
    from types import SimpleNamespace

    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    community = make_community('probeland')
    author = api_baseline.user2
    db.session.commit()
    make_community_member(author, community)
    written = set(glob.glob(f'{ARCHIVED_DIR}/*'))
    yield SimpleNamespace(app=app, community=community, author=author,
                          baseline=api_baseline)
    for path in set(glob.glob(f'{ARCHIVED_DIR}/*')) - written:
        if os.path.isfile(path):
            os.unlink(path)


def a_post(env, body=None, replies=0, suffix='1'):
    """A post by `env.author` with `replies` replies."""
    post = make_post(env.community, env.author,
                     ap_id=f'https://test.piefed.local/p/{suffix}')
    post.body = body
    post.body_html = f'<p>{body}</p>' if body else None
    db.session.commit()
    for index in range(replies):
        make_post_reply(post, env.author, body=f'reply {index}')
    post.reply_count = replies
    db.session.commit()
    return post


def archive_of(post):
    """What the post's archive file holds."""
    with gzip.open(post.archived, 'rb') as handle:
        return orjson.loads(handle.read())


class TestWhatIsWrittenAndWhatIsRemoved:
    """Which posts are archived, and what moves from the rows to the file."""

    def test_a_long_post_is_archived(self, env):
        post = a_post(env, body='x' * 300, suffix='long')
        archive_post(post.id, None)
        db.session.expire_all()
        post = db.session.get(Post, post.id)
        assert post.archived == f'{ARCHIVED_DIR}/post_{post.id}.json.gz'
        assert os.path.isfile(post.archived)

    def test_the_body_moves_out_of_the_row_and_into_the_file(self, env):
        post = a_post(env, body='x' * 300, suffix='body')
        archive_post(post.id, None)
        db.session.expire_all()
        post = db.session.get(Post, post.id)
        assert post.body is None
        assert post.body_html is None
        assert archive_of(post)['body'] == 'x' * 300
        assert archive_of(post)['body_html'] == '<p>' + 'x' * 300 + '</p>'

    def test_the_archive_says_which_version_it_is(self, env):
        post = a_post(env, body='x' * 300, suffix='version')
        archive_post(post.id, None)
        db.session.expire_all()
        payload = archive_of(db.session.get(Post, post.id))
        assert payload['version'] == 1
        assert payload['id'] == post.id

    def test_the_replies_move_with_it(self, env):
        post = a_post(env, body='x' * 300, replies=3, suffix='replies')
        archive_post(post.id, None)
        db.session.expire_all()
        post = db.session.get(Post, post.id)
        assert PostReply.query.filter_by(post_id=post.id).count() == 0
        bodies = [reply['body'] for reply in archive_of(post)['replies']]
        assert sorted(bodies) == ['reply 0', 'reply 1', 'reply 2']

    def test_each_reply_leaves_a_row_behind(self, env):
        """`ArchivedPostReply` is what still ties a user to a comment that is no longer in `post_reply`."""
        post = a_post(env, body='x' * 300, replies=2, suffix='rows')
        reply_ids = sorted(reply.id for reply
                           in PostReply.query.filter_by(post_id=post.id))
        archive_post(post.id, None)
        db.session.expire_all()
        rows = ArchivedPostReply.query.filter_by(post_id=post.id).all()
        assert sorted(row.post_reply_id for row in rows) == reply_ids
        assert {row.user_id for row in rows} == {env.author.id}

    def test_a_reply_somebody_bookmarked_is_kept(self, env):
        """A bookmark points at the `post_reply` row, so the reply is archived and kept as well."""
        post = a_post(env, body='x' * 300, replies=1, suffix='bookmarked')
        reply = PostReply.query.filter_by(post_id=post.id).one()
        db.session.add(PostReplyBookmark(user_id=env.author.id,
                                         post_reply_id=reply.id))
        db.session.commit()
        archive_post(post.id, None)
        db.session.expire_all()
        assert PostReply.query.filter_by(post_id=post.id).count() == 1
        assert ArchivedPostReply.query.filter_by(post_id=post.id).count() == 1

    def test_a_short_post_with_no_replies_is_left_alone(self, env):
        """The archive's own url would be longer than the body it saves."""
        post = a_post(env, body='short', suffix='short')
        archive_post(post.id, None)
        db.session.expire_all()
        post = db.session.get(Post, post.id)
        assert post.archived is None
        assert post.body == 'short'

    def test_a_post_with_no_body_and_no_replies_is_left_alone(self, env):
        post = a_post(env, body=None, suffix='nobody')
        archive_post(post.id, None)
        db.session.expire_all()
        assert db.session.get(Post, post.id).archived is None

    def test_a_short_post_with_replies_is_archived(self, env):
        """One reply is enough to make a short post worth archiving."""
        post = a_post(env, body='short', replies=1, suffix='shortreplies')
        archive_post(post.id, None)
        db.session.expire_all()
        assert db.session.get(Post, post.id).archived is not None

    def test_nothing_is_written_for_a_post_that_does_not_exist(self, env):
        before = set(glob.glob(f'{ARCHIVED_DIR}/*'))
        archive_post(999999, None)
        assert set(glob.glob(f'{ARCHIVED_DIR}/*')) == before


class TestArchivingTwice:
    """A second run has nothing left to save, and would write an empty archive over the only copy of the text."""

    def test_the_archive_is_not_replaced_with_an_empty_one(self, env):
        post = a_post(env, body='x' * 300, replies=2, suffix='twice')
        archive_post(post.id, None)
        db.session.expire_all()
        post = db.session.get(Post, post.id)
        first = archive_of(post)

        archive_post(post.id, None)

        db.session.expire_all()
        post = db.session.get(Post, post.id)
        again = archive_of(post)
        assert again['body'] == first['body'] == 'x' * 300
        assert len(again['replies']) == len(first['replies']) == 2

    def test_the_path_does_not_change(self, env):
        post = a_post(env, body='x' * 300, suffix='twicepath')
        archive_post(post.id, None)
        db.session.expire_all()
        first = db.session.get(Post, post.id).archived
        archive_post(post.id, None)
        db.session.expire_all()
        assert db.session.get(Post, post.id).archived == first

    def test_a_reply_added_after_archiving_is_not_swept_up(self, env):
        """The loop that deletes replies would remove it without adding it to the file."""
        post = a_post(env, body='x' * 300, suffix='twicereply')
        archive_post(post.id, None)
        db.session.expire_all()
        post = db.session.get(Post, post.id)
        make_post_reply(post, env.author, body='after the archive')
        db.session.commit()

        archive_post(post.id, None)

        db.session.expire_all()
        assert PostReply.query.filter_by(post_id=post.id).count() == 1

    def test_the_caller_would_not_ask_twice(self, env):
        """The maintenance task's query leaves archived posts out already, so the guard is a second line of defence."""
        from pathlib import Path

        source = Path('app/shared/tasks/maintenance.py').read_text(encoding='utf8')
        assert 'p.archived IS NULL' in source


class TestThePostsGeneratedImages:
    """The generated sizes of a post's picture go; the link to the original stays."""

    def an_image(self, post, local=True):
        """The post's picture, with its two generated files on disk, or in the bucket when `local` is false."""
        os.makedirs('app/static/media/posts/ab/cd', exist_ok=True)
        if local:
            image = File(file_path='app/static/media/posts/ab/cd/probe.png',
                         thumbnail_path='app/static/media/posts/ab/cd/probe_t.png',
                         source_url='https://peer.test/probe.png')
        else:
            image = File(
                file_path=f'https://{current_app.config["S3_PUBLIC_URL"]}/posts/a.png',
                thumbnail_path=f'https://{current_app.config["S3_PUBLIC_URL"]}/posts/t.png',
                source_url='https://peer.test/probe.png')
        db.session.add(image)
        db.session.commit()
        if local:
            for path in (image.file_path, image.thumbnail_path):
                with open(path, 'wb') as handle:
                    handle.write(b'x')
        post.image_id = image.id
        db.session.commit()
        return image

    def test_the_local_files_are_deleted(self, env):
        post = a_post(env, body='x' * 300, suffix='image')
        image = self.an_image(post)
        paths = (image.file_path, image.thumbnail_path)
        archive_post(post.id, None)
        assert [os.path.exists(path) for path in paths] == [False, False]

    def test_the_columns_are_cleared(self, env):
        post = a_post(env, body='x' * 300, suffix='imagecols')
        image = self.an_image(post)
        archive_post(post.id, None)
        db.session.expire_all()
        fresh = db.session.get(File, image.id)
        assert fresh.file_path is None
        assert fresh.thumbnail_path is None

    def test_the_source_url_is_kept(self, env):
        """It names the peer's original, which archiving does not own."""
        post = a_post(env, body='x' * 300, suffix='imagesource')
        image = self.an_image(post)
        archive_post(post.id, None)
        db.session.expire_all()
        assert db.session.get(File, image.id).source_url == \
            'https://peer.test/probe.png'

    def test_an_image_with_no_files_of_its_own(self, env):
        """A picture only the peer holds: there is nothing here to delete, and the post is still archived."""
        post = a_post(env, body='x' * 300, suffix='imageremote')
        image = File(source_url='https://peer.test/probe.png')
        db.session.add(image)
        db.session.commit()
        post.image_id = image.id
        db.session.commit()
        archive_post(post.id, None)
        db.session.expire_all()
        assert db.session.get(Post, post.id).archived is not None
        assert db.session.get(File, image.id).source_url == 'https://peer.test/probe.png'

    def test_an_image_row_that_is_gone(self, env, monkeypatch):
        """A foreign key keeps the File row in place, so its absence is simulated at the session."""
        post = a_post(env, body='x' * 300, suffix='imagemissing')
        image = self.an_image(post)
        post_id, image_id = post.id, image.id

        import app.shared.archive as archive

        real_get_task_session = archive.get_task_session

        def session_without_the_file():
            session = real_get_task_session()
            original_get = session.get

            def get(model, identity, *args, **keywords):
                if model is File and identity == image_id:
                    return None
                return original_get(model, identity, *args, **keywords)

            session.get = get
            return session

        monkeypatch.setattr(archive, 'get_task_session', session_without_the_file)
        archive_post(post_id, None)
        monkeypatch.undo()

        db.session.expire_all()
        assert db.session.get(Post, post_id).archived is not None
        # The files are still there, because the row that names them was hidden.
        assert os.path.exists('app/static/media/posts/ab/cd/probe.png')
        os.unlink('app/static/media/posts/ab/cd/probe.png')
        os.unlink('app/static/media/posts/ab/cd/probe_t.png')

    def test_a_file_that_is_already_off_disk(self, env):
        post = a_post(env, body='x' * 300, suffix='imagegone')
        image = self.an_image(post)
        os.unlink(image.file_path)
        os.unlink(image.thumbnail_path)
        archive_post(post.id, None)
        db.session.expire_all()
        assert db.session.get(File, image.id).file_path is None

    def test_a_short_post_still_loses_its_generated_images(self, env):
        """They go before the early return for a short post, since they can be made again from `source_url`."""
        post = a_post(env, body='short', suffix='imageshort')
        image = self.an_image(post)
        paths = (image.file_path, image.thumbnail_path)
        archive_post(post.id, None)
        db.session.expire_all()
        assert [os.path.exists(path) for path in paths] == [False, False]
        assert db.session.get(Post, post.id).archived is None


class TestWhatTheArchiveSaysAboutEachReply:
    """The fields of each reply in the file, and the tree they form."""

    def test_the_fields_a_reader_needs(self, env):
        post = a_post(env, body='x' * 300, replies=1, suffix='fields')
        archive_post(post.id, None)
        db.session.expire_all()
        entry = archive_of(db.session.get(Post, post.id))['replies'][0]
        for key in ('id', 'body', 'body_html', 'posted_at', 'score', 'ranking',
                    'parent_id', 'user_id', 'depth', 'path', 'author_name',
                    'author_id', 'author_user_name', 'author_ap_id'):
            assert key in entry, key

    def test_the_author_is_named(self, env):
        post = a_post(env, body='x' * 300, replies=1, suffix='author')
        archive_post(post.id, None)
        db.session.expire_all()
        entry = archive_of(db.session.get(Post, post.id))['replies'][0]
        assert entry['author_id'] == env.author.id
        assert entry['author_user_name'] == env.author.user_name

    def test_a_nested_reply_keeps_its_parent(self, env):
        post = a_post(env, body='x' * 300, suffix='nested')
        parent = make_post_reply(post, env.author, body='parent')
        child = make_post_reply(post, env.author, body='child')
        # `make_post_reply` builds top-level replies; `post_replies` walks the
        # tree by `parent_id`/`depth`/`path`, so a child has to be made one.
        child.parent_id = parent.id
        child.depth = 1
        child.path = [post.id, parent.id, child.id]
        parent.path = [post.id, parent.id]
        parent.child_count = 1
        post.reply_count = 2
        db.session.commit()
        parent_id = parent.id
        archive_post(post.id, None)
        db.session.expire_all()
        entries = archive_of(db.session.get(Post, post.id))['replies']
        # The archive keeps the tree rather than flattening it: each entry
        # carries its own `replies`, which is what `serialize_tree` recurses
        # into. So a child is inside its parent, not beside it.
        assert len(entries) == 1
        assert entries[0]['body'] == 'parent'
        assert len(entries[0]['replies']) == 1
        assert entries[0]['replies'][0]['body'] == 'child'
        assert entries[0]['replies'][0]['parent_id'] == parent_id
        assert entries[0]['replies'][0]['depth'] == 1


class TestTheImagesKeptInS3:
    """The same clean-up for pictures in the bucket. `s3_key_from_url` finds the key, so a host that only begins like
    ours names no object.
    """

    @pytest.fixture
    def bucket(self, monkeypatch):
        monkeypatch.setitem(current_app.config, 'S3_PUBLIC_URL', 'cdn.example')
        monkeypatch.setitem(current_app.config, 'S3_BUCKET', 'pyfedi-test')
        monkeypatch.setattr('app.shared.archive.store_files_in_s3', lambda: True)

        class Connection:
            """Records what is deleted. `archive_post` also puts the archive itself when S3 is on, so that must answer
            too.
            """

            def __init__(self):
                self.deleted = []
                self.put = []

            def delete_object(self, Bucket, Key):
                self.deleted.append((Bucket, Key))

            def put_object(self, Bucket, Key, Body, ContentType=None,
                           ContentEncoding=None):
                self.put.append((Bucket, Key))

        return Connection()

    def an_s3_image(self, post, file_path, thumbnail_path):
        image = File(file_path=file_path, thumbnail_path=thumbnail_path,
                     source_url='https://peer.test/probe.png')
        db.session.add(image)
        db.session.commit()
        post.image_id = image.id
        db.session.commit()
        return image

    def test_both_generated_images_are_deleted_by_key(self, env, bucket):
        post = a_post(env, body='x' * 300, suffix='s3image')
        self.an_s3_image(post, 'https://cdn.example/posts/ab/cd/probe.png',
                         'https://cdn.example/posts/ab/cd/probe_t.png')

        archive_post(post.id, bucket)

        assert bucket.deleted == [('pyfedi-test', 'posts/ab/cd/probe_t.png'),
                                  ('pyfedi-test', 'posts/ab/cd/probe.png')]

    def test_the_columns_are_cleared_either_way(self, env, bucket):
        post = a_post(env, body='x' * 300, suffix='s3cols')
        image = self.an_s3_image(post, 'https://cdn.example/posts/ab/cd/a.png',
                                 'https://cdn.example/posts/ab/cd/t.png')

        archive_post(post.id, bucket)

        db.session.expire_all()
        fresh = db.session.get(File, image.id)
        assert fresh.file_path is None and fresh.thumbnail_path is None

    @pytest.mark.parametrize('path', ['https://cdn.example/../../secret.png',
                                      'https://cdn.example.evil.test/a.png',
                                      'https://cdn.example/',
                                      'https://peer.test/a.png'])
    def test_a_path_that_names_no_object_of_ours(self, env, bucket, path):
        post = a_post(env, body='x' * 300, suffix='s3junk')
        self.an_s3_image(post, path, path)

        archive_post(post.id, bucket)

        assert bucket.deleted == []

    def test_an_instance_not_using_s3(self, env, bucket, monkeypatch):
        monkeypatch.setattr('app.shared.archive.store_files_in_s3', lambda: False)
        post = a_post(env, body='x' * 300, suffix='s3off')
        self.an_s3_image(post, 'https://cdn.example/posts/ab/cd/a.png',
                         'https://cdn.example/posts/ab/cd/t.png')

        archive_post(post.id, bucket)

        assert bucket.deleted == []
