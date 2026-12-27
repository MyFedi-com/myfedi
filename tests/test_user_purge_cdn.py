"""What is left of a banned user's files: on disk, in the database and at the CDN.

A deleted file's URL goes on answering from the CDN until it is purged there, so removing it from disk is only half of a
takedown. This covers `User.delete_dependencies` and `purge_content`, the images of posts and replies,
`File.delete_from_disk`, and the size of a Cloudflare purge. `env` configures a CDN and records in `purged` the URLs
that would be purged.
"""
import os

import pytest
from flask import current_app, g
from sqlalchemy import text

from app import db
from app.models import File, Post, PostReply, Site, User, user_file


@pytest.fixture
def env(app, api_baseline, monkeypatch, tmp_path):
    from types import SimpleNamespace

    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    monkeypatch.setitem(current_app.config, 'CLOUDFLARE_ZONE_ID', 'zone')
    monkeypatch.setitem(current_app.config, 'CLOUDFLARE_API_TOKEN', 'token')
    monkeypatch.setitem(current_app.config, 'DEBUG', True)
    purged = []
    monkeypatch.setattr('app.models.flush_cdn_cache_task',
                        lambda urls: purged.extend(urls))
    return SimpleNamespace(baseline=api_baseline, purged=purged,
                           server=current_app.config['SERVER_URL'])


def a_file(path, on_disk=True):
    """A File row for `path`, with a byte on disk unless `on_disk` is false."""
    file = File(file_path=path)
    db.session.add(file)
    db.session.commit()
    if on_disk:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'wb') as handle:
            handle.write(b'x')
    return file


def cleanup(*paths):
    for path in paths:
        if os.path.isfile(path):
            os.unlink(path)


def url_for(env, path):
    """The public URL of a file under app/."""
    return path.replace('app/', f'{env.server}/')


UPLOAD = 'app/static/media/users/zz/zz/upload_longname.webp'
AVATAR = 'app/static/media/users/zz/zz/avatar_longname.webp'
POSTIMG = 'app/static/media/posts/zz/zz/postimg_longname.webp'
REPLYIMG = 'app/static/media/posts/zz/zz/replyimg_longname.webp'


class TestABannedUsersUploads:
    """The images a user uploaded, tied to the account by `user_file`."""

    def an_upload(self, user, path=UPLOAD, on_disk=True):
        file = a_file(path, on_disk=on_disk)
        db.session.execute(user_file.insert().values(user_id=user.id,
                                                     file_id=file.id))
        db.session.commit()
        return file

    def test_the_cdn_is_purged(self, env):
        user = env.baseline.user2
        self.an_upload(user)
        try:
            user.delete_dependencies()

            assert url_for(env, UPLOAD) in env.purged
        finally:
            cleanup(UPLOAD)

    def test_the_file_is_removed_from_disk(self, env):
        user = env.baseline.user2
        self.an_upload(user)
        try:
            user.delete_dependencies()

            assert not os.path.isfile(UPLOAD)
        finally:
            cleanup(UPLOAD)

    def test_the_row_is_not_orphaned(self, env):
        """Without its association nothing could find the File row again."""
        user = env.baseline.user2
        file = self.an_upload(user)
        file_id = file.id
        try:
            user.delete_dependencies()
            db.session.commit()

            assert db.session.get(File, file_id) is None
        finally:
            cleanup(UPLOAD)

    def test_the_association_goes(self, env):
        user = env.baseline.user2
        self.an_upload(user)
        try:
            user.delete_dependencies()
            db.session.commit()

            assert db.session.execute(
                text('SELECT count(*) FROM user_file WHERE user_id = :u'),
                {'u': user.id}).scalar() == 0
        finally:
            cleanup(UPLOAD)

    def test_purge_cdn_false_removes_the_file_without_purging(self, env):
        user = env.baseline.user2
        self.an_upload(user)
        try:
            user.delete_dependencies(purge_cdn=False)

            assert env.purged == []
            assert not os.path.isfile(UPLOAD)
        finally:
            cleanup(UPLOAD)

    def test_a_file_another_user_also_uploaded_is_kept(self, env):
        """Losing this user's association is not the same as nobody owning the file."""
        user, other = env.baseline.user2, env.baseline.user3
        file = self.an_upload(user)
        db.session.execute(user_file.insert().values(user_id=other.id,
                                                     file_id=file.id))
        db.session.commit()
        file_id = file.id
        try:
            user.delete_dependencies()
            db.session.commit()

            assert db.session.get(File, file_id) is not None
            assert os.path.isfile(UPLOAD)
            assert env.purged == []
            rows = db.session.execute(
                text('SELECT user_id FROM user_file WHERE file_id = :f'),
                {'f': file_id}).scalars().all()
            assert rows == [other.id]
        finally:
            cleanup(UPLOAD)


class TestWhatPurgeContentPurges:
    """`purge_content` from end to end: what reaches the CDN, and what becomes of the posts."""

    def a_user_with_everything(self, env):
        user = env.baseline.user2
        avatar = a_file(AVATAR)
        upload = a_file(UPLOAD)
        post_image = a_file(POSTIMG)
        user.avatar_id = avatar.id
        db.session.execute(user_file.insert().values(user_id=user.id,
                                                     file_id=upload.id))
        post = db.session.get(Post, env.baseline.post1.id)  # named, not .first()
        post.image_id = post_image.id
        db.session.commit()
        return user

    def test_every_file_reaches_the_cdn_purge(self, env):
        user = self.a_user_with_everything(env)
        try:
            user.purge_content(flush=True)

            for path in (AVATAR, UPLOAD, POSTIMG):
                assert url_for(env, path) in env.purged, path
        finally:
            cleanup(AVATAR, UPLOAD, POSTIMG)

    def test_flush_false_purges_nothing(self, env):
        """The files still go from disk."""
        user = self.a_user_with_everything(env)
        reply_image = a_file(REPLYIMG)
        reply = PostReply.query.filter_by(user_id=user.id).first()
        reply.image_id = reply_image.id
        db.session.commit()
        try:
            user.purge_content(flush=False)

            assert env.purged == []
            for path in (AVATAR, UPLOAD, POSTIMG, REPLYIMG):
                assert not os.path.isfile(path), path
        finally:
            cleanup(AVATAR, UPLOAD, POSTIMG, REPLYIMG)

    def test_one_purge_names_every_file_once(self, env, monkeypatch):
        user = self.a_user_with_everything(env)
        requests = []
        monkeypatch.setattr('app.models.flush_cdn_cache_task', requests.append)
        try:
            user.purge_content(flush=True)

            assert len(requests) == 1
            assert sorted(requests[0]) == sorted(url_for(env, path) for path in (AVATAR, UPLOAD, POSTIMG))
        finally:
            cleanup(AVATAR, UPLOAD, POSTIMG)

    def test_a_purge_that_fails_part_way_still_purges_what_it_deleted(self, env, monkeypatch):
        """The files are gone from disk by then, so an edge must not go on serving them."""
        user = self.a_user_with_everything(env)

        def fails(self, cache_urls=None):
            raise RuntimeError('the post would not go')

        monkeypatch.setattr(Post, 'delete_dependencies', fails)
        try:
            with pytest.raises(RuntimeError, match='the post would not go'):
                user.purge_content(flush=True)

            assert sorted(env.purged) == sorted(url_for(env, path) for path in (AVATAR, UPLOAD, POSTIMG))
        finally:
            cleanup(AVATAR, UPLOAD, POSTIMG)

    def test_the_posts_are_soft_deleted_by_default(self, env):
        """`soft` comes before `flush`, so a `flush` passed by position would delete the rows for good."""
        user = self.a_user_with_everything(env)
        post_ids = [post.id for post in Post.query.filter_by(user_id=user.id)]
        try:
            user.purge_content(flush=True)

            for post_id in post_ids:
                post = db.session.get(Post, post_id)
                assert post is not None and post.deleted is True
        finally:
            cleanup(AVATAR, UPLOAD, POSTIMG)

    def test_soft_false_really_deletes_them(self, env):
        user = self.a_user_with_everything(env)
        post_ids = [post.id for post in Post.query.filter_by(user_id=user.id)]
        try:
            user.purge_content(soft=False, flush=True)

            for post_id in post_ids:
                assert db.session.get(Post, post_id) is None
        finally:
            cleanup(AVATAR, UPLOAD, POSTIMG)


class TestAFileAlreadyGoneFromDisk:
    """Whether the local copy is still there says nothing about whether an edge still holds it."""

    def test_a_missing_file_is_still_purged(self, env):
        file = a_file(UPLOAD, on_disk=False)

        file.delete_from_disk()

        assert env.purged == [url_for(env, UPLOAD)]

    def test_a_missing_thumbnail_is_still_purged(self, env):
        file = File(thumbnail_path=UPLOAD)
        db.session.add(file)
        db.session.commit()

        file.delete_from_disk()

        assert env.purged == [url_for(env, UPLOAD)]

    def test_a_file_that_is_there_is_purged_and_unlinked(self, env):
        file = a_file(UPLOAD)
        file.file_name = 'upload_longname.webp'   # our upload's record: only a record that is ours unlinks a path
        db.session.commit()
        try:
            file.delete_from_disk()

            assert env.purged == [url_for(env, UPLOAD)]
            assert not os.path.isfile(UPLOAD)
        finally:
            cleanup(UPLOAD)

    def test_a_file_that_vanishes_between_the_test_and_the_unlink(self, env,
                                                                 monkeypatch):
        """Something else may remove the file between the two calls. The purge must still happen."""
        file = a_file(UPLOAD)

        def vanishing_unlink(path):
            raise FileNotFoundError(path)

        # `app.models.os` IS the os module, so this patch is global -- including
        # for this test's own cleanup, which is why it is undone first.
        monkeypatch.setattr('app.models.os.unlink', vanishing_unlink)
        try:
            file.delete_from_disk()

            assert env.purged == [url_for(env, UPLOAD)]
        finally:
            monkeypatch.undo()
            cleanup(UPLOAD)

    def test_purge_cdn_false_still_means_no_purge(self, env):
        file = a_file(UPLOAD, on_disk=False)

        file.delete_from_disk(purge_cdn=False)

        assert env.purged == []

    def test_a_row_with_no_paths_purges_nothing(self, env):
        file = File()
        db.session.add(file)
        db.session.commit()

        file.delete_from_disk()

        assert env.purged == []

    def test_an_s3_url_is_purged_by_its_own_branch(self, env, monkeypatch):
        """A file in S3 is purged without looking at the local disk."""
        monkeypatch.setitem(current_app.config, 'S3_PUBLIC_URL', 'cdn.example')
        monkeypatch.setattr('app.models._store_files_in_s3', lambda: True)
        monkeypatch.setattr('app.shared.tasks.s3.delete_from_s3',
                            type('_Task', (), {
                                'delay': staticmethod(lambda keys: None),
                                '__call__': staticmethod(lambda keys: None)})())
        file = File(file_path='https://cdn.example/posts/zz/zz/aaaa_longname.webp')
        db.session.add(file)
        db.session.commit()

        file.delete_from_disk()

        assert env.purged == ['https://cdn.example/posts/zz/zz/aaaa_longname.webp']


class TestAPostsImageAtTheEdge:
    """Deleting a post or a reply purges its image. A caller that deletes many posts passes `cache_urls`, collects the
    URLs and makes one request for them all.
    """

    def a_post_with_an_image(self, env, path=POSTIMG):
        """The baseline's post1, fetched by id: an unordered `.first()` may return a post that has no reply."""
        post = db.session.get(Post, env.baseline.post1.id)
        post.image_id = a_file(path).id
        db.session.commit()
        return post

    def test_deleting_a_post_purges_its_image(self, env):
        post = self.a_post_with_an_image(env)
        try:
            post.delete_dependencies()

            assert env.purged == [url_for(env, POSTIMG)]
        finally:
            cleanup(POSTIMG)

    def test_a_caller_that_collects_gets_the_url_instead(self, env):
        """Nothing is flushed here, so a caller deleting a hundred posts still makes one request."""
        post = self.a_post_with_an_image(env)
        collected = []
        try:
            post.delete_dependencies(cache_urls=collected)

            assert collected == [url_for(env, POSTIMG)]
            assert env.purged == []
        finally:
            cleanup(POSTIMG)

    def test_the_replies_images_go_in_the_same_list(self, env):
        from app.models import PostReply

        post = self.a_post_with_an_image(env)
        reply = db.session.get(PostReply, env.baseline.reply1.id)
        assert reply.post_id == post.id
        reply_image = 'app/static/media/posts/zz/zz/replyimg_longname.webp'
        reply.image_id = a_file(reply_image).id
        db.session.commit()
        try:
            post.delete_dependencies()

            assert sorted(env.purged) == sorted([url_for(env, POSTIMG),
                                                 url_for(env, reply_image)])
        finally:
            cleanup(POSTIMG, reply_image)

    def test_deleting_a_reply_on_its_own_purges_its_image(self, env):
        from app.models import PostReply

        reply = db.session.get(PostReply, env.baseline.reply1.id)
        reply_image = 'app/static/media/posts/zz/zz/replyimg_longname.webp'
        reply.image_id = a_file(reply_image).id
        db.session.commit()
        try:
            reply.delete_dependencies()

            assert env.purged == [url_for(env, reply_image)]
        finally:
            cleanup(reply_image)

    def test_a_post_with_no_image_flushes_nothing(self, env):
        post = db.session.get(Post, env.baseline.post1.id)

        post.delete_dependencies()

        assert env.purged == []

    SECOND_IMAGE = 'app/static/media/posts/zz/zz/second_longname.webp'

    def two_posts_with_images(self, env):
        """Two, because a caller that collects and one that lets each post flush purge the same URLs. Only the number of
        requests tells them apart.
        """
        posts = Post.query.filter_by(user_id=env.baseline.user2.id).order_by(
            Post.id).limit(2).all()
        assert len(posts) == 2
        posts[0].image_id = a_file(POSTIMG).id
        posts[1].image_id = a_file(self.SECOND_IMAGE).id
        db.session.commit()
        return posts

    @pytest.fixture
    def flushes(self, monkeypatch):
        """Every call to `flush_cdn_cache`, with its list, patched where the
        methods under test look it up."""
        import app.models as models

        recorded = []
        original = models.flush_cdn_cache
        monkeypatch.setattr(models, 'flush_cdn_cache',
                            lambda urls: (recorded.append(urls), original(urls))[1])
        return recorded

    def test_a_community_flushes_once_for_all_its_posts(self, env, flushes):
        from app.models import Community

        posts = self.two_posts_with_images(env)
        community = db.session.get(Community, posts[0].community_id)
        try:
            community.delete_dependencies()

            assert len(flushes) == 1
            assert sorted(flushes[0]) == sorted([url_for(env, POSTIMG),
                                                 url_for(env, self.SECOND_IMAGE)])
        finally:
            cleanup(POSTIMG, self.SECOND_IMAGE)

    def test_a_banned_domain_flushes_once_for_all_its_posts(self, env, flushes):
        from app.models import Domain

        posts = self.two_posts_with_images(env)
        domain = Domain(name='spam.example', post_count=2)
        db.session.add(domain)
        db.session.commit()
        for post in posts:
            post.domain_id = domain.id
        db.session.commit()
        try:
            domain.purge_content()

            assert len(flushes) == 1
            assert sorted(flushes[0]) == sorted([url_for(env, POSTIMG),
                                                 url_for(env, self.SECOND_IMAGE)])
        finally:
            cleanup(POSTIMG, self.SECOND_IMAGE)

    def test_a_banned_domain_deletes_the_posts_too(self, env):
        from app.models import Domain

        posts = self.two_posts_with_images(env)
        domain = Domain(name='spam.example', post_count=2)
        db.session.add(domain)
        db.session.commit()
        post_ids = []
        for post in posts:
            post.domain_id = domain.id
            post_ids.append(post.id)
        db.session.commit()
        try:
            domain.purge_content()

            for post_id in post_ids:
                assert db.session.get(Post, post_id) is None
        finally:
            cleanup(POSTIMG, self.SECOND_IMAGE)

    def test_a_banned_domain_removes_the_images_from_disk(self, env):
        from app.models import Domain

        posts = self.two_posts_with_images(env)
        domain = Domain(name='spam.example', post_count=2)
        db.session.add(domain)
        db.session.commit()
        for post in posts:
            post.domain_id = domain.id
        db.session.commit()
        try:
            domain.purge_content()

            assert not os.path.isfile(POSTIMG)
            assert not os.path.isfile(self.SECOND_IMAGE)
        finally:
            cleanup(POSTIMG, self.SECOND_IMAGE)


class TestTheSizeOfACloudflarePurge:
    """Cloudflare takes at most 30 files per purge request and answers 400 to a longer list, so a longer purge is split.
    """

    @pytest.fixture
    def cloudflare(self, app, monkeypatch, http_mock):
        """The purge endpoint of a configured zone, answering 200."""
        monkeypatch.setitem(current_app.config, 'CLOUDFLARE_ZONE_ID', 'zone')
        monkeypatch.setitem(current_app.config, 'CLOUDFLARE_API_TOKEN', 'token')
        route = http_mock.post(
            'https://api.cloudflare.com/client/v4/zones/zone/purge_cache'
        ).respond(200, json={'success': True})
        return route

    def sent(self, route):
        """The bodies of the requests made, in order."""
        import meteorjson as orjson

        return [orjson.loads(call.request.content) for call in route.calls]

    def test_thirty_files_go_in_one_request(self, cloudflare):
        from app.models import flush_cdn_cache_task

        urls = [f'https://x.test/{index}.webp' for index in range(30)]
        flush_cdn_cache_task(urls)

        assert self.sent(cloudflare) == [{'files': urls}]

    def test_thirty_one_files_are_split(self, cloudflare):
        from app.models import flush_cdn_cache_task

        urls = [f'https://x.test/{index}.webp' for index in range(31)]
        flush_cdn_cache_task(urls)

        assert self.sent(cloudflare) == [{'files': urls[:30]}, {'files': urls[30:]}]

    def test_a_hundred_files_are_split_into_four(self, cloudflare):
        from app.models import flush_cdn_cache_task

        urls = [f'https://x.test/{index}.webp' for index in range(100)]
        flush_cdn_cache_task(urls)

        batches = self.sent(cloudflare)
        assert [len(batch['files']) for batch in batches] == [30, 30, 30, 10]
        assert [url for batch in batches for url in batch['files']] == urls

    def test_a_single_string_is_still_one_file(self, cloudflare):
        from app.models import flush_cdn_cache_task

        flush_cdn_cache_task('https://x.test/one.webp')

        assert self.sent(cloudflare) == [{'files': ['https://x.test/one.webp']}]

    def test_purge_everything_is_not_split(self, cloudflare):
        from app.models import flush_cdn_cache_task

        flush_cdn_cache_task('all')

        assert self.sent(cloudflare) == [{'purge_everything': True}]

    def test_a_refusal_is_logged_rather_than_swallowed(self, app, monkeypatch,
                                                      http_mock, caplog):
        """A rejected purge must not look like a successful one."""
        import logging

        monkeypatch.setitem(current_app.config, 'CLOUDFLARE_ZONE_ID', 'zone')
        monkeypatch.setitem(current_app.config, 'CLOUDFLARE_API_TOKEN', 'token')
        http_mock.post(
            'https://api.cloudflare.com/client/v4/zones/zone/purge_cache'
        ).respond(400, json={'errors': [{'message': 'too many files'}]})

        from app.models import flush_cdn_cache_task

        with caplog.at_level(logging.WARNING):
            flush_cdn_cache_task(['https://x.test/one.webp'])

        assert 'CDN purge refused' in caplog.text
        assert '400' in caplog.text

    def test_no_zone_configured_sends_nothing(self, app, monkeypatch, http_mock):
        monkeypatch.setitem(current_app.config, 'CLOUDFLARE_ZONE_ID', '')
        monkeypatch.setitem(current_app.config, 'CLOUDFLARE_API_TOKEN', '')

        from app.models import flush_cdn_cache_task

        # No route is registered, so any request at all raises out of respx --
        # which is the assertion. Registering one and checking call_count == 0
        # fails the fixture's own assert_all_called instead.
        flush_cdn_cache_task(['https://x.test/one.webp'])

        assert list(http_mock.calls) == []
