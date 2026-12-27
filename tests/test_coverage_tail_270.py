"""Small decisions across `app/utils.py`, `app/models.py` and `app/model_helpers.py`: whether a purge or an S3 delete
runs at once or is queued, the languages a form offers, posts with a blocked image, the warnings to a reader who blocked
a community's instance or was banned from it, guessing a MIME type, and how a feed names its people.
"""
from unittest.mock import patch

import pytest
from flask import current_app, g

from app import db
from app.models import (Community, File, Instance, Language, Post, Site, Tag, User,
                        utcnow)
from app.models import flush_cdn_cache
from app.utils import (blocked_instances, get_deduped_post_ids, guess_mime_type,
                       languages_for_form, posts_with_blocked_images,
                       show_reason_why_no_federation)
from tests.factories import (make_community, make_community_member, make_feed,
                             make_instance, make_post, make_user)


@pytest.fixture
def env(app, api_baseline):
    from types import SimpleNamespace

    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    community = make_community('sweepland')
    author = make_user(api_baseline.instance_local, 'sweepauthor', local=True)
    db.session.commit()
    make_community_member(author, community)
    db.session.commit()
    return SimpleNamespace(app=app, community=community, author=author,
                           baseline=api_baseline)


class TestWhenTheCdnIsPurged:
    """It is called after a file is deleted. If it did nothing, the edge would go on serving a removed image."""

    @pytest.fixture
    def configured(self, env, monkeypatch):
        monkeypatch.setitem(current_app.config, 'CLOUDFLARE_ZONE_ID', 'a zone')
        monkeypatch.setitem(current_app.config, 'CLOUDFLARE_API_TOKEN', 'a token')
        return env

    def test_a_purge_runs_inline_under_debug(self, configured, monkeypatch):
        monkeypatch.setattr(configured.app, 'debug', True, raising=False)
        called = []

        with patch('app.models.flush_cdn_cache_task',
                   side_effect=lambda url: called.append(url)):
            flush_cdn_cache('https://cdn.example/x.webp')

        assert called == ['https://cdn.example/x.webp']

    def test_a_purge_is_queued_otherwise(self, configured, monkeypatch):
        monkeypatch.setattr(configured.app, 'debug', False, raising=False)
        queued = []

        class Task:
            @staticmethod
            def delay(url):
                queued.append(url)

        with patch('app.models.flush_cdn_cache_task', Task):
            flush_cdn_cache('https://cdn.example/x.webp')

        assert queued == ['https://cdn.example/x.webp']

    def test_an_instance_with_no_cdn_purges_nothing(self, env, monkeypatch):
        """Otherwise every deleted file would queue a task that can only fail."""
        monkeypatch.setitem(current_app.config, 'CLOUDFLARE_ZONE_ID', '')
        monkeypatch.setitem(current_app.config, 'CLOUDFLARE_API_TOKEN', '')
        called = []

        class Task:
            @staticmethod
            def delay(url):
                called.append(url)

        with patch('app.models.flush_cdn_cache_task', Task):
            flush_cdn_cache('https://cdn.example/x.webp')

        assert called == []


class TestWhenAPostsVideoIsDeletedFromTheBucket:
    """`Post.delete_dependencies` removes a mirrored video and an archived post's JSON from the bucket. Once the row is
    gone nothing names the file, so a delete that was never queued leaves it there for good.
    """

    @pytest.fixture
    def in_s3(self, env, monkeypatch):
        for key, value in (('S3_ACCESS_KEY', 'a key'),
                           ('S3_ACCESS_SECRET', 'a secret'),
                           ('S3_ENDPOINT', 'https://s3.example'),
                           ('S3_BUCKET', 'a-bucket'),
                           ('S3_PUBLIC_URL', 'cdn.example')):
            monkeypatch.setitem(current_app.config, key, value)
        return env

    def _video_post(self, env, suffix):
        from app.constants import POST_TYPE_VIDEO

        post = make_post(env.community, env.author,
                         ap_id=f'https://test.piefed.local/v/{suffix}')
        post.type = POST_TYPE_VIDEO
        post.url = 'https://cdn.example/videos/ab/cd/clip_longname.mp4'
        db.session.commit()
        return post

    def test_the_delete_runs_inline_under_debug(self, in_s3, monkeypatch):
        monkeypatch.setattr(in_s3.app, 'debug', True, raising=False)
        post = self._video_post(in_s3, 'debug')
        deleted = []

        with patch('app.shared.tasks.s3.delete_from_s3',
                   side_effect=lambda keys: deleted.append(keys)):
            post.delete_dependencies()

        assert deleted == [['videos/ab/cd/clip_longname.mp4']]

    def test_the_delete_is_queued_otherwise(self, in_s3, monkeypatch):
        monkeypatch.setattr(in_s3.app, 'debug', False, raising=False)
        post = self._video_post(in_s3, 'queued')
        queued = []

        class Task:
            def __call__(self, keys):
                raise AssertionError('called directly rather than queued')

            @staticmethod
            def delay(keys):
                queued.append(keys)

        with patch('app.shared.tasks.s3.delete_from_s3', Task()):
            post.delete_dependencies()

        assert queued == [['videos/ab/cd/clip_longname.mp4']]

    def test_an_archived_posts_json_is_deleted_inline_under_debug(self, in_s3, monkeypatch):
        """The archive holds the post's own text. This delete has its own copy of the dispatch code."""
        monkeypatch.setattr(in_s3.app, 'debug', True, raising=False)
        post = make_post(in_s3.community, in_s3.author,
                         ap_id='https://test.piefed.local/v/archived')
        post.archived = 'https://cdn.example/archived/post_9.json.gz'
        db.session.commit()
        deleted = []

        with patch('app.shared.tasks.s3.delete_from_s3',
                   side_effect=lambda keys: deleted.append(keys)):
            post.delete_dependencies()

        assert deleted == [['archived/post_9.json.gz']]


class TestWhichLanguagesAFormOffers:
    """`languages_for_form`."""

    def _languages(self, env):
        english = Language(code='en', name='English')
        german = Language(code='de', name='German')
        french = Language(code='fr', name='French')
        db.session.add_all([english, german, french])
        db.session.commit()
        return english, german, french

    def test_an_accounts_chosen_reading_languages_are_offered(self, env):
        """This is the list a post may be written in, so it decides who can read it. It is a select, hence the order by
        name.
        """
        english, german, french = self._languages(env)
        env.author.read_language_ids = [german.id, english.id]
        db.session.commit()

        with env.app.test_request_context('/'):
            with patch('app.utils.current_user', env.author):
                offered = languages_for_form()

        names = [name for _id, name in offered if name]
        assert 'English' in names and 'German' in names
        assert 'French' not in names
        assert names == sorted(names)

    def test_an_account_with_no_choice_is_offered_the_site_language(self, env):
        """An empty list would leave a form that cannot be submitted."""
        english, german, french = self._languages(env)
        env.author.read_language_ids = []
        db.session.commit()

        with env.app.test_request_context('/'):
            with patch('app.utils.current_user', env.author):
                offered = languages_for_form()

        assert offered != []


class TestThePostsMatchingABlockedImage:
    """`posts_with_blocked_images` lists the posts whose image matches the blocklist. It compares the bits of the PDQ
    hashes, so near-duplicates match too.
    """

    def _blocked(self, hash_bits):
        db.session.execute(
            db.text("INSERT INTO blocked_image (hash, note) VALUES (:hash, :note)"),
            {'hash': hash_bits, 'note': 'a probe'})
        db.session.commit()

    def _post_with_hash(self, env, suffix, hash_bits):
        image = File(source_url=f'https://peer.example/{suffix}.png', hash=hash_bits)
        db.session.add(image)
        db.session.commit()
        post = make_post(env.community, env.author,
                         ap_id=f'https://test.piefed.local/b/{suffix}')
        post.image_id = image.id
        db.session.commit()
        return post

    def test_a_post_whose_image_matches_is_listed(self, env):
        bits = '0' * 256
        self._blocked(bits)
        post = self._post_with_hash(env, 'match', bits)

        assert post.id in posts_with_blocked_images()

    def test_a_post_whose_image_does_not_match_is_not(self, env):
        self._blocked('0' * 256)
        post = self._post_with_hash(env, 'nomatch', '1' * 256)

        assert post.id not in posts_with_blocked_images()

    def test_a_deleted_post_is_not_listed(self, env):
        """A deleted post is already gone from every page."""
        bits = '0' * 256
        self._blocked(bits)
        post = self._post_with_hash(env, 'deleted', bits)
        post.deleted = True
        db.session.commit()

        assert post.id not in posts_with_blocked_images()

    def test_a_post_with_no_hashed_image_is_not_listed(self, env):
        image = File(source_url='https://peer.example/plain.png')
        db.session.add(image)
        db.session.commit()
        post = make_post(env.community, env.author,
                         ap_id='https://test.piefed.local/b/nohash')
        post.image_id = image.id
        db.session.commit()
        self._blocked('0' * 256)

        assert post.id not in posts_with_blocked_images()


class TestWhyAPostWillNotFederate:
    """`show_reason_why_no_federation` flashes a warning on a community's page. Nothing else tells a member that what
    they write here will not reach the community.
    """

    def test_an_instance_the_reader_blocked_is_explained(self, env):
        from app import cache
        from app.models import InstanceBlock

        peer = make_instance('blocked.example')
        db.session.commit()
        db.session.add(InstanceBlock(user_id=env.author.id, instance_id=peer.id))
        db.session.commit()
        cache.delete_memoized(blocked_instances, env.author.id)
        flashed = []

        with env.app.test_request_context('/'):
            with patch('app.utils.current_user', env.author), \
                    patch('app.utils.flash',
                          side_effect=lambda message, category=None: flashed.append(message)):
                show_reason_why_no_federation(peer.id)

        assert len(flashed) == 1
        assert 'blocked.example' in str(flashed[0])

    def test_an_instance_with_no_block_or_ban_says_nothing(self, env):
        peer = make_instance('fine.example')
        db.session.commit()
        flashed = []

        with env.app.test_request_context('/'):
            with patch('app.utils.current_user', env.author), \
                    patch('app.utils.flash',
                          side_effect=lambda message, category=None: flashed.append(message)):
                show_reason_why_no_federation(peer.id)

        assert flashed == []


class TestGuessingAMimeType:
    """The guess becomes the `ContentType` of an object in the bucket, which a browser obeys."""

    def test_a_known_extension_is_guessed(self, env):
        assert guess_mime_type('posts/ab/cd/x.webp') == 'image/webp'

    def test_a_known_non_image_type_is_not_forced_to_an_image(self, env):
        """The fallback answers `image/<ext>`, which is right for `.webp` by luck. A type that is no image tells the two
        answers apart.
        """
        assert guess_mime_type('archived/post_1.json') == 'application/json'
        assert guess_mime_type('archived/post_1.json.gz') != 'image/gz'

    def test_an_unknown_extension_becomes_an_image_of_that_type(self, env):
        """Lets a format that is newer than Python's own table still be served as an image."""
        assert guess_mime_type('posts/ab/cd/x.jxl') == 'image/jxl'

    def test_no_extension_at_all_becomes_octet_stream(self, env):
        """A browser downloads this type instead of rendering it, which is safe for unknown bytes."""
        assert guess_mime_type('posts/ab/cd/x') == 'application/octet-stream'


class TestWhatAFeedSaysAboutItsPeople:
    """`Feed.creator` and `Feed.parent_feed_name`."""

    def test_the_creator_is_named_by_ap_id_when_there_is_one(self, env):
        """A remote account's `ap_id` is `name@host`. A local account has none."""
        remote = make_user(env.baseline.instance_remote, 'remotefeedowner')
        db.session.commit()
        feed = make_feed(env.baseline.instance_remote, 'remotefeed')
        feed.user_id = remote.id
        db.session.commit()

        assert feed.creator() == remote.ap_id

    def test_a_local_creator_is_named_by_username(self, env):
        feed = make_feed(env.baseline.instance_local, 'localfeed')
        feed.user_id = env.author.id
        db.session.commit()
        assert env.author.ap_id is None

        assert feed.creator() == env.author.user_name

    def test_a_child_feed_names_its_parent(self, env):
        parent = make_feed(env.baseline.instance_local, 'parentfeed')
        parent.title = 'The Parent'
        child = make_feed(env.baseline.instance_local, 'childfeed')
        db.session.commit()
        child.parent_feed_id = parent.id
        db.session.commit()

        assert child.parent_feed_name() == 'The Parent'

    def test_a_top_level_feed_names_no_parent(self, env, recwarn):
        """SQLAlchemy warns when asked to load a NULL key, and may raise in a later release. Most feeds have no parent,
        so the lookup must be skipped.
        """
        feed = make_feed(env.baseline.instance_local, 'toplevelfeed')
        feed.parent_feed_id = None
        db.session.commit()

        assert feed.parent_feed_name() == ''
        assert [str(warning.message) for warning in recwarn
                if 'NULL primary key' in str(warning.message)] == []
