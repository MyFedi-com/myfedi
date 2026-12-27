"""A microblog's derived title, labels and link in `create_post`, and the files `Post.delete_dependencies` removes with
a post: the video in object storage and the archived replies.
"""
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from flask import g

from app import db
from app.activitypub.util import create_post
from app.constants import POST_TYPE_VIDEO
from app.models import ArchivedPostReply, File, Post, Site
from tests.factories import (make_community, make_community_member, make_instance,
                             make_post, make_post_reply, make_site, make_user)

PUBLIC = 'https://www.w3.org/ns/activitystreams#Public'


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    community = make_community('videoland')
    author = make_user(api_baseline.instance_local, 'videoauthor', local=True)
    db.session.commit()
    make_community_member(author, community)
    return SimpleNamespace(app=app, community=community, author=author,
                           baseline=api_baseline)


@pytest.fixture
def ingest(db_session, http_mock):
    """A remote author and a community to attach a microblog to.

    The ingest fetches any link in the body, so `http_mock` is needed; most tests have no link, so unused routes are
    allowed.
    """
    http_mock._assert_all_called = False
    author = make_user(make_instance('m.example'), 'alice')
    community = make_community()
    make_site()
    return SimpleNamespace(author=author, community=community, http_mock=http_mock)


def _delete_recording_s3(post):
    """Run `post.delete_dependencies()` with the disk left alone, and return the S3 keys it asked to delete. Outside
    debug the task is called through `.delay`, so the recorder answers that too.
    """
    asked = []

    class Recorder:
        def __call__(self, keys):
            asked.append(keys)

        def delay(self, keys):
            asked.append(keys)

    with patch('app.shared.tasks.s3.delete_from_s3', Recorder()), \
            patch.object(File, 'delete_from_disk',
                         lambda self, *args, **kwargs: None):
        post.delete_dependencies()
        db.session.commit()
    return asked


def a_note(content, fields=None):
    """A Create wrapping a Note without a title, so a title is derived."""
    obj = {
        'id': 'https://m.example/users/alice/statuses/1',
        'type': 'Note',
        'content': content,
        'attributedTo': 'https://m.example/users/alice',
        'to': [PUBLIC],
    }
    if fields:
        obj.update(fields)
    return {'id': 'https://m.example/users/alice/statuses/1/activity',
            'type': 'Create', 'to': [PUBLIC], 'object': obj}


class TestTheTitleAMicroblogGets:
    """A Note has no `name`, so the title comes from the body, and is then read for the labels a poster typed."""

    def test_the_title_comes_from_the_body(self, ingest):
        post = create_post(False, ingest.community,
                           a_note('<p>a sentence long enough to become a title</p>'),
                           ingest.author)

        assert post is not None
        assert 'a sentence long enough to become a title' in post.title

    def test_an_nsfl_marker_in_the_derived_title_sets_the_flag(self, ingest):
        """A Mastodon poster has no NSFL field, so the convention is to type it. Readers filter on the column."""
        post = create_post(False, ingest.community,
                           a_note('<p>[NSFL] something upsetting at some length</p>'),
                           ingest.author)

        assert post.nsfl is True

    @pytest.mark.parametrize('marker', ['[NSFL]', '(NSFL)', '[COMBAT]'])
    def test_every_nsfl_spelling_is_recognised(self, ingest, marker):
        post = create_post(False, ingest.community,
                           a_note(f'<p>{marker} something upsetting at some length</p>'),
                           ingest.author)

        assert post.nsfl is True

    def test_the_marker_is_matched_without_regard_to_case(self, ingest):
        post = create_post(False, ingest.community,
                           a_note('<p>[nsfl] something upsetting at some length</p>'),
                           ingest.author)

        assert post.nsfl is True

    @pytest.mark.parametrize('marker', ['[NSFW]', '(NSFW)'])
    def test_an_nsfw_marker_sets_the_other_flag(self, ingest, marker):
        """Separate checks: a post can carry both labels."""
        post = create_post(False, ingest.community,
                           a_note(f'<p>{marker} something explicit at some length</p>'),
                           ingest.author)

        assert post.nsfw is True
        assert post.nsfl is False

    def test_a_post_marked_both_ways_carries_both_flags(self, ingest):
        post = create_post(
            False, ingest.community,
            a_note('<p>[NSFL] [NSFW] something at some considerable length</p>'),
            ingest.author)

        assert post.nsfl is True
        assert post.nsfw is True

    def test_an_ordinary_microblog_carries_neither(self, ingest):
        """The control: a wrong label hides the post from everybody who filters on it."""
        post = create_post(False, ingest.community,
                           a_note('<p>an ordinary sentence of some length</p>'),
                           ingest.author)

        assert post.nsfl is False
        assert post.nsfw is False

    def test_a_heading_that_is_a_link_becomes_the_posts_url(self, ingest):
        """A WordPress or Ghost post arrives with its title as a linked `<h1>`. That link wins over any in the body."""
        ingest.http_mock.head('https://m.example/articles/1').respond(
            200, headers={'Content-Type': 'text/html'})
        ingest.http_mock.get('https://m.example/articles/1').respond(
            200, headers={'Content-Type': 'text/html'}, text='<html></html>')

        # The heading's link is on the author's own host, which the search through the body leaves out, so only the
        # heading can give this url.
        post = create_post(
            False, ingest.community,
            a_note('<h1><a href="https://m.example/articles/1">A Published Article</a>'
                   '</h1><p>see also <a href="https://other.example/elsewhere">this</a>'
                   ' at some length</p>'),
            ingest.author)

        assert post.url == 'https://m.example/articles/1'
        assert 'A Published Article' in post.title

    def test_a_link_in_the_body_becomes_the_posts_url(self, ingest):
        """A Note about a link becomes a link post, with a thumbnail and cross-posts."""
        ingest.http_mock.head('https://news.example/story').respond(
            200, headers={'Content-Type': 'text/html'})
        ingest.http_mock.get('https://news.example/story').respond(
            200, headers={'Content-Type': 'text/html'}, text='<html></html>')

        post = create_post(
            False, ingest.community,
            a_note('<p>look at this <a href="https://news.example/story">story</a> '
                   'which is quite interesting</p>'),
            ingest.author)

        assert post.url == 'https://news.example/story'


class TestWhatADeletedVideoPostRemoves:
    """The S3 key is derived from the url. Asking for the url itself would delete nothing and leave the video in the
    bucket.
    """

    @pytest.fixture
    def s3_on(self, env, monkeypatch):
        for key, value in (('S3_ACCESS_KEY', 'a key'),
                           ('S3_ACCESS_SECRET', 'a secret'),
                           ('S3_ENDPOINT', 'https://s3.example'),
                           ('S3_BUCKET', 'a-bucket'),
                           ('S3_PUBLIC_URL', 'cdn.example')):
            monkeypatch.setitem(env.app.config, key, value)
        return env

    def _delete(self, env, post):
        """Run the deletion and return the S3 keys it asked for."""
        return _delete_recording_s3(post)

    def test_the_key_is_derived_from_the_url(self, s3_on):
        post = make_post(s3_on.community, s3_on.author,
                         ap_id='https://test.piefed.local/v/1')
        post.type = POST_TYPE_VIDEO
        post.url = 'https://cdn.example/videos/ab/cd/clip_longname.mp4'
        db.session.commit()

        asked = self._delete(s3_on, post)

        assert asked == [['videos/ab/cd/clip_longname.mp4']]

    def test_a_video_post_with_no_url_asks_for_nothing(self, s3_on):
        post = make_post(s3_on.community, s3_on.author,
                         ap_id='https://test.piefed.local/v/2')
        post.type = POST_TYPE_VIDEO
        post.url = None
        db.session.commit()

        assert self._delete(s3_on, post) == []

    def test_a_post_that_is_not_a_video_asks_for_nothing(self, s3_on):
        """A link post's url is somebody else's page."""
        post = make_post(s3_on.community, s3_on.author,
                         ap_id='https://test.piefed.local/v/3')
        post.url = 'https://news.example/story'
        db.session.commit()

        assert self._delete(s3_on, post) == []

    def test_an_image_post_mirrored_to_the_bucket_is_not_deleted_by_this_arm(self, s3_on):
        """An image post's file belongs to its `File` row, which deletes it. The url can also be shared with a
        cross-post that still shows the image.
        """
        from app.constants import POST_TYPE_IMAGE

        post = make_post(s3_on.community, s3_on.author,
                         ap_id='https://test.piefed.local/v/5')
        post.type = POST_TYPE_IMAGE
        post.url = 'https://cdn.example/posts/ab/cd/picture.webp'
        db.session.commit()

        assert self._delete(s3_on, post) == []

    def test_nothing_is_asked_for_when_s3_is_not_configured(self, env):
        post = make_post(env.community, env.author,
                         ap_id='https://test.piefed.local/v/4')
        post.type = POST_TYPE_VIDEO
        post.url = 'https://cdn.example/videos/ab/cd/clip_longname.mp4'
        db.session.commit()

        assert self._delete(env, post) == []


class TestWhatADeletedArchivedPostRemoves:
    """An archived post's replies live in a file, in S3 or on disk."""

    @pytest.fixture
    def archived(self, env):
        post = make_post(env.community, env.author,
                         ap_id='https://test.piefed.local/a/1')
        reply = make_post_reply(post, env.author, body='an archived reply')
        db.session.commit()
        db.session.add(ArchivedPostReply(post_id=post.id, user_id=env.author.id,
                                         post_reply_id=reply.id))
        db.session.commit()
        env.post = post
        env.reply = reply
        return env

    def _delete(self, env, post):
        return _delete_recording_s3(post)

    def test_the_archive_object_is_deleted_from_s3(self, archived, monkeypatch):
        for key, value in (('S3_ACCESS_KEY', 'a key'),
                           ('S3_ACCESS_SECRET', 'a secret'),
                           ('S3_ENDPOINT', 'https://s3.example'),
                           ('S3_BUCKET', 'a-bucket'),
                           ('S3_PUBLIC_URL', 'cdn.example')):
            monkeypatch.setitem(archived.app.config, key, value)
        archived.post.archived = 'https://cdn.example/archives/1.json.gz'
        db.session.commit()

        asked = self._delete(archived, archived.post)

        assert asked == [['archives/1.json.gz']]

    def test_the_archived_replies_go_with_the_post(self, archived):
        """These rows go whether or not the file exists."""
        archived.post.archived = 'app/static/media/archives/nothing-here.json.gz'
        post_id = archived.post.id
        db.session.commit()

        self._delete(archived, archived.post)

        assert ArchivedPostReply.query.filter_by(post_id=post_id).count() == 0

    def test_a_local_archive_file_is_unlinked(self, archived, tmp_path):
        path = tmp_path / 'archive.json.gz'
        path.write_bytes(b'archived replies')
        archived.post.archived = str(path)
        db.session.commit()

        self._delete(archived, archived.post)

        assert not os.path.isfile(path)

    def test_a_post_that_was_never_archived_asks_for_nothing(self, archived):
        archived.post.archived = None
        db.session.commit()

        assert self._delete(archived, archived.post) == []
