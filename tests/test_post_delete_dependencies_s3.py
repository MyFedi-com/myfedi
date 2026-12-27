"""What deleting a Post removes from this instance's object storage: the mirrored video named by `Post.url` and the
archived reply tree named by `Post.archived`.

delete_from_s3 takes object keys, not URLs. `Post.url` can be written by a peer, and cross-posts share one url, so a
file goes only when it is ours and no other row names it.
"""
import os

import pytest
from flask import current_app, g

from app import db
from app.constants import POST_TYPE_VIDEO
from app.models import File, Post, Site


@pytest.fixture
def env(app, api_baseline, tmp_path, monkeypatch):
    """The baseline data on an instance that stores files in S3 behind cdn.example."""
    from types import SimpleNamespace

    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    monkeypatch.setitem(current_app.config, 'S3_PUBLIC_URL', 'cdn.example')
    monkeypatch.setattr('app.models._store_files_in_s3', lambda: True)
    return SimpleNamespace(app=app, tmp_path=tmp_path, baseline=api_baseline)


@pytest.fixture
def deleted_keys(monkeypatch):
    """Every key handed to `delete_from_s3`, called directly or through `.delay`."""
    seen = []
    monkeypatch.setattr(
        'app.shared.tasks.s3.delete_from_s3',
        type('_Task', (), {'delay': staticmethod(lambda keys: seen.extend(keys)),
                           '__call__': staticmethod(lambda keys: seen.extend(keys))})())
    return seen


def a_video_post(baseline, url, **columns):
    post = Post(user_id=baseline.user2.id, community_id=baseline.community1.id,
                title='a clip', type=POST_TYPE_VIDEO, url=url,
                posted_at=baseline.post1.posted_at,
                last_active=baseline.post1.last_active, **columns)
    db.session.add(post)
    db.session.commit()
    return post


class TestTheMirroredVideo:
    """The video named by `Post.url`."""
    def test_the_key_and_not_the_url_reaches_the_task(self, env, deleted_keys):
        post = a_video_post(env.baseline, 'https://cdn.example/posts/aa/bb/clip_longname.mp4')

        post.delete_dependencies()

        assert deleted_keys == ['posts/aa/bb/clip_longname.mp4']

    def test_a_cross_post_still_playing_it_keeps_it(self, env, deleted_keys):
        url = 'https://cdn.example/posts/aa/bb/clip_longname.mp4'
        first = a_video_post(env.baseline, url)
        a_video_post(env.baseline, url)

        first.delete_dependencies()

        assert deleted_keys == []

    def test_the_last_row_naming_it_does_delete_it(self, env, deleted_keys):
        url = 'https://cdn.example/posts/aa/bb/clip_longname.mp4'
        first = a_video_post(env.baseline, url)
        second = a_video_post(env.baseline, url)
        db.session.delete(first)
        db.session.commit()

        second.delete_dependencies()

        assert deleted_keys == ['posts/aa/bb/clip_longname.mp4']

    def test_a_file_row_still_pointing_at_it_keeps_it(self, env, deleted_keys):
        url = 'https://cdn.example/posts/aa/bb/clip_longname.mp4'
        db.session.add(File(source_url=url))
        db.session.commit()
        post = a_video_post(env.baseline, url)

        post.delete_dependencies()

        assert deleted_keys == []

    @pytest.mark.parametrize('url', [
        'https://cdn.example/../../secret.mp4',
        'https://cdn.example/%2e%2e/secret.mp4',
        'https://cdn.example/',
        'https://cdn.example.evil.test/clip.mp4',
        'https://peer.test/posts/aa/bb/clip_longname.mp4',
        None,
    ])
    def test_a_url_that_names_no_object_of_ours(self, env, deleted_keys, url):
        post = a_video_post(env.baseline, url)

        post.delete_dependencies()

        assert deleted_keys == []

    def test_a_post_that_is_not_a_video(self, env, deleted_keys):
        """Anything stored for another kind of post belongs to its File row."""
        post = a_video_post(env.baseline, 'https://cdn.example/posts/aa/bb/clip_longname.mp4')
        post.type = POST_TYPE_VIDEO + 1
        db.session.commit()

        post.delete_dependencies()

        assert deleted_keys == []

    def test_an_instance_not_using_s3(self, env, deleted_keys, monkeypatch):
        monkeypatch.setattr('app.models._store_files_in_s3', lambda: False)
        post = a_video_post(env.baseline, 'https://cdn.example/posts/aa/bb/clip_longname.mp4')

        post.delete_dependencies()

        assert deleted_keys == []


class TestTheArchivedReplyTree:
    """The archive named by `Post.archived`: an S3 URL or a path on disk. Our own code writes it, but it goes through
    the same check as `url`.
    """

    def test_an_archive_in_s3(self, env, deleted_keys):
        post = a_video_post(env.baseline, None,
                            archived='https://cdn.example/archive/aa/bb/x.json.gz')

        post.delete_dependencies()

        assert deleted_keys == ['archive/aa/bb/x.json.gz']

    def test_an_archive_on_disk_is_unlinked(self, env, deleted_keys):
        path = str(env.tmp_path / 'archive.json.gz')
        with open(path, 'wb') as handle:
            handle.write(b'gzipped replies')
        post = a_video_post(env.baseline, None, archived=path)

        post.delete_dependencies()

        assert deleted_keys == []
        assert not os.path.exists(path)

    def test_an_archive_path_that_has_already_gone(self, env, deleted_keys):
        post = a_video_post(env.baseline, None,
                            archived=str(env.tmp_path / 'never-written.gz'))

        post.delete_dependencies()

        assert deleted_keys == []

    def test_an_archive_url_climbing_out_of_the_bucket(self, env, deleted_keys):
        post = a_video_post(env.baseline, None,
                            archived='https://cdn.example/../../secret.gz')

        post.delete_dependencies()

        assert deleted_keys == []

    def test_no_archive_at_all(self, env, deleted_keys):
        post = a_video_post(env.baseline, None)

        post.delete_dependencies()

        assert deleted_keys == []
