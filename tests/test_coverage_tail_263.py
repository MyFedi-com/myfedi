"""What `new_post` and `new_reply` write when a post or comment arrives from another server: the flags a community
imposes, whether it may be indexed, the edited marker, how the body is read, image attachments and event banners, and
the author's own upvote.

Also the cases where content must not be lost: the AI detector is down, there is no Site row yet, or two workers deliver
the same reply.
"""
from unittest.mock import patch

import httpx
import pytest
from flask import current_app

from app import db
from app.activitypub.util import create_post
from app.constants import POST_TYPE_EVENT, POST_TYPE_IMAGE
from app.models import File, Post, PostReply, PostVote, Site
from app.utils import set_setting
from app.shared.new_content import new_post, new_reply
from tests.factories import (make_community, make_instance, make_post, make_site, make_user)

PUBLIC = 'https://www.w3.org/ns/activitystreams#Public'
FOLLOWERS = 'https://m.example/users/alice/followers'
LONG_BODY = 'A sentence that has to be long enough to reach the AI check. ' * 6


@pytest.fixture
def ingest(db_session):
    """A remote author, a community and the Site row. Remote images are not cached locally, which keeps
    `make_image_sizes` out of these tests.
    """
    make_instance('test.piefed.local', software='piefed')
    author = make_user(make_instance('m.example'), 'alice')
    community = make_community()
    make_site()
    set_setting('cache_remote_images_locally', False)
    db.session.commit()
    return author, community


def create_activity(obj_extra=None, activity_type='Create', **activity_extra):
    """A Create wrapping a public object with a title, as for an ordinary article."""
    activity = {
        'id': 'https://m.example/users/alice/statuses/1/activity',
        'type': activity_type,
        'object': {
            'id': 'https://m.example/users/alice/statuses/1',
            'type': 'Page',
            'name': 'An article from somewhere else',
            'content': '<p>hello world, at some length so a title can be derived</p>',
            'attributedTo': 'https://m.example/users/alice',
            'to': [PUBLIC],
            'cc': [FOLLOWERS],
            **(obj_extra or {}),
        },
    }
    activity.update(activity_extra)
    return activity


def ingested(ingest, obj_extra=None, **kwargs):
    author, community = ingest
    return create_post(False, community, create_activity(obj_extra, **kwargs), author)


class TestWhatTheCommunityImposesOnAPost:
    """The community's flags override what the peer said about its own post. A missed one shows the post to somebody who
    filters it out.
    """

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_nsfw_community_marks_the_post_nsfw(self, ingest):
        """Lemmy before 0.19.8 let a post in an nsfw community be flagged as safe."""
        author, community = ingest
        community.nsfw = True
        db.session.commit()

        post = ingested(ingest)

        assert post.nsfw is True

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_nsfl_community_marks_the_post_nsfl(self, ingest):
        author, community = ingest
        community.nsfl = True
        db.session.commit()

        post = ingested(ingest)

        assert post.nsfl is True

    def test_an_ai_generated_community_marks_the_post_too(self, ingest):
        author, community = ingest
        community.ai_generated = True
        db.session.commit()

        post = ingested(ingest)

        assert post.ai_generated is True

    def test_a_private_community_makes_the_post_unindexable(self, ingest):
        """The author allows indexing, so only this rule keeps the post out of search."""
        author, community = ingest
        community.private = True
        db.session.commit()

        post = ingested(ingest)

        assert post.indexable is False

    @pytest.mark.usefixtures('nsfw_shown')
    def test_an_ordinary_community_imposes_none_of_them(self, ingest):
        """The control for the four tests above."""
        post = ingested(ingest)

        assert (post.nsfw, post.nsfl, post.ai_generated) == (False, False, False)
        assert post.indexable is True


class TestWhoMayIndexThePost:
    """A peer's `searchableBy`, stored as whether the post may be indexed."""

    def test_a_non_public_searchable_by_makes_the_post_unindexable(self, ingest):
        """`searchableBy` is the peer's statement about search, and anything but the Public collection means no."""
        post = ingested(ingest, {'searchableBy': FOLLOWERS})

        assert post.indexable is False

    def test_a_public_searchable_by_leaves_it_indexable(self, ingest):
        post = ingested(ingest, {'searchableBy': PUBLIC})

        assert post.indexable is True


class TestTheEditedMarker:
    """Which activities mark the stored post as edited."""

    def test_an_update_activity_marks_the_post_edited(self, ingest):
        """An Update arrives here when a peer edits a post this instance never received."""
        post = ingested(ingest, activity_type='Update')

        assert post.edited_at is not None

    def test_a_create_activity_does_not(self, ingest):
        post = ingested(ingest)

        assert post.edited_at is None


class TestHowTheBodyIsRead:
    """A body can arrive as `source` markdown, `text/html`, `text/markdown` or bare content."""

    def test_a_markdown_media_type_keeps_the_markdown_as_the_body(self, ingest):
        post = ingested(ingest, {'mediaType': 'text/markdown',
                                 'content': 'a **bold** claim'})

        assert post.body == 'a **bold** claim'
        assert '<strong>bold</strong>' in post.body_html

    def test_an_html_media_type_stores_the_rendered_html(self, ingest):
        """Here `body` is the text and `body_html` is the peer's sanitised markup."""
        post = ingested(ingest, {'mediaType': 'text/html',
                                 'content': '<p>a <strong>bold</strong> claim</p>'})

        assert 'bold' in post.body
        assert '<strong>bold</strong>' in post.body_html

    def test_a_markdown_source_wins_over_the_media_type(self, ingest):
        """Storing the peer's own markdown is better than text recovered from its HTML."""
        post = ingested(ingest, {
            'mediaType': 'text/html',
            'content': '<p>rendered</p>',
            'source': {'mediaType': 'text/markdown', 'content': 'the *real* source'}})

        assert post.body == 'the *real* source'

    def test_a_body_with_no_media_type_is_wrapped_and_allowlisted(self, ingest):
        """This is what Mastodon sends."""
        post = ingested(ingest, {'content': 'bare text with no markup'})

        assert post.body_html.startswith('<p>')
        assert 'bare text' in post.body


class TestAnImageAttachment:
    """`is_image_url` sends a HEAD request for a url it cannot judge. The mock requires the request to be made, which
    shows that the attachment was treated as an image.
    """

    IMAGE_URL = 'https://m.example/pictures/one.png'

    @pytest.fixture(autouse=True)
    def head_answers_png(self, http_mock):
        http_mock.head(self.IMAGE_URL).mock(
            return_value=httpx.Response(200, headers={'content-type': 'image/png'}))

    def _image_attachment(self, **extra):
        return {'attachment': [{'type': 'Image', 'url': self.IMAGE_URL, **extra}]}

    @pytest.mark.parametrize('file_path', ['app/static/media/users/xx/yy/victim.png', '/etc/passwd',
                                           'app/static/media/../../app/models.py'])
    def test_a_file_path_on_the_attachment_is_never_stored(self, ingest, file_path):
        """`File.delete_from_disk` unlinks this path, so a peer could otherwise have any file the application can write
        deleted by deleting its post.
        """
        post = ingested(ingest, self._image_attachment(file_path=file_path))

        assert post.type == POST_TYPE_IMAGE
        assert db.session.get(File, post.image_id).file_path is None

    def test_an_attachment_with_no_file_path_stores_none(self, ingest):
        """An empty string would count as a path."""
        post = ingested(ingest, self._image_attachment())

        assert db.session.get(File, post.image_id).file_path is None

    def test_the_alt_text_is_taken_from_the_attachment_name(self, ingest):
        post = ingested(ingest, self._image_attachment(name='a cat on a wall'))

        assert db.session.get(File, post.image_id).alt_text == 'a cat on a wall'


class TestAnEventsBanner:
    """The image of an incoming event."""

    EVENT_KEYS = {
        'startTime': '2030-01-01T10:00:00',
        'endTime': '2030-01-01T12:00:00',
        'timezone': 'Europe/London',
        'maximumAttendeeCapacity': 50,
        'participantCount': 0,
        'onlineLink': '',
        'joinMode': 'free',
        'externalParticipationUrl': '',
        'anonymousParticipation': False,
        'isOnline': False,
        'buyTicketsLink': '',
        'feeCurrency': 'GBP',
        'feeAmount': 0,
        'location': {'type': 'Place', 'name': 'somewhere'},
    }

    def test_an_events_image_becomes_the_posts_file(self, ingest):
        """An Event carries its banner as `image`, not as an attachment."""
        post = ingested(ingest, {'type': 'Event',
                                 'image': {'type': 'Image',
                                           'url': 'https://m.example/banners/one.png'},
                                 **self.EVENT_KEYS})

        assert post.type == POST_TYPE_EVENT
        assert post.image_id is not None
        assert db.session.get(File, post.image_id).source_url == \
            'https://m.example/banners/one.png'

    def test_an_event_with_no_image_has_no_file(self, ingest):
        post = ingested(ingest, {'type': 'Event', **self.EVENT_KEYS})

        assert post.image_id is None
        assert File.query.count() == 0


class TestTheAuthorsOwnUpvote:
    """The upvote an author casts on their own new post."""

    def test_the_author_gets_a_vote_row(self, ingest):
        post = ingested(ingest)

        vote = PostVote.query.filter_by(post_id=post.id).one()
        assert (vote.user_id, vote.author_id, vote.effect) == (post.user_id, post.user_id, 1)

    def test_a_local_authors_upvote_list_is_invalidated(self, db_session):
        """`recently_upvoted_posts` is memoized and draws the arrow of a post already voted on, so a stale list would
        show the author's own new post as unvoted.
        """
        make_instance('test.piefed.local', software='piefed')
        local_instance = make_instance('localhost')
        author = make_user(local_instance, 'localalice', local=True)
        community = make_community()
        make_site()
        set_setting('cache_remote_images_locally', False)
        db.session.commit()
        invalidated = []

        with patch('app.models.cache.delete_memoized',
                   side_effect=lambda func, *args: invalidated.append(args)):
            post = create_post(False, community, create_activity(), author)

        assert post is not None
        assert (author.id,) in invalidated

    def test_a_remote_authors_list_is_not_touched(self, ingest):
        """A remote author reads no pages here."""
        author, community = ingest
        invalidated = []

        with patch('app.models.cache.delete_memoized',
                   side_effect=lambda func, *args: invalidated.append(args)):
            ingested(ingest)

        assert (author.id,) not in invalidated


class TestWhenTheAiDetectorCannotBeReached:
    """The detector is a third-party service, and a post must not be lost because it is down."""

    @pytest.fixture
    def detecting(self, ingest, monkeypatch):
        monkeypatch.setitem(current_app.config, 'DETECT_AI_ENDPOINT',
                            'https://detector.example/check')
        return ingest

    def test_a_post_survives_an_endpoint_that_cannot_be_reached(self, detecting):
        with patch('app.shared.new_content.get_request',
                   side_effect=ConnectionError('no route to host')):
            post = ingested(detecting, {'content': f'<p>{LONG_BODY}</p>'})

        assert post is not None
        assert db.session.get(Post, post.id).ai_generated is False

    def test_a_reply_survives_it_too(self, detecting):
        """`new_reply` has its own copy of the check."""
        author, community = detecting
        post = make_post(community, author, ap_id='https://m.example/p/1')
        db.session.commit()

        with patch('app.shared.new_content.get_request',
                   side_effect=ConnectionError('no route to host')):
            reply = new_reply(author, post, None, LONG_BODY, f'<p>{LONG_BODY}</p>',
                                  True, None, False, False,
                                  request_json={'id': 'https://m.example/activities/r1',
                                                'type': 'Create',
                                                'object': {'id': 'https://m.example/r/1'}})

        assert reply is not None
        assert reply.ap_id == 'https://m.example/r/1'

    def test_an_account_that_is_not_new_is_never_checked(self, detecting):
        """This keeps the instance from sending every post it receives to a third party."""
        author, community = detecting
        author.created = None
        db.session.commit()
        calls = []

        with patch('app.shared.new_content.get_request', side_effect=lambda *a, **k: calls.append(a)):
            ingested(detecting, {'content': f'<p>{LONG_BODY}</p>'})

        assert calls == []


class TestWhatAReplyDoesWithNoSiteRow:
    """Creating posts and replies when the site row does not exist."""

    def test_the_reply_is_stored_when_there_is_no_site_row(self, db_session):
        """`flask init-db` creates the row, and federation can arrive before it has run."""
        make_instance('test.piefed.local', software='piefed')
        author = make_user(make_instance('m.example'), 'alice')
        community = make_community()
        db.session.commit()
        post = make_post(community, author, ap_id='https://m.example/p/2')
        db.session.commit()
        assert db.session.get(Site, 1) is None

        reply = new_reply(author, post, None, 'a reply', '<p>a reply</p>',
                              True, None, False, False)

        assert reply is not None
        assert reply.body == 'a reply'

    def test_a_reply_the_comment_filters_look_at_is_stored_too(self, db_session):
        """`this` counts as low effort, so the filter reads a flag of the missing Site; an ordinary body never gets that
        far. An unsaved `Site()` has None for the flag, which leaves the filter off.
        """
        make_instance('test.piefed.local', software='piefed')
        author = make_user(make_instance('m.example'), 'alice')
        community = make_community()
        db.session.commit()
        post = make_post(community, author, ap_id='https://m.example/p/4')
        db.session.commit()
        assert db.session.get(Site, 1) is None

        reply = new_reply(author, post, None, 'this', '<p>this</p>',
                              True, None, False, False)

        assert reply is not None
        assert reply.body == 'this'

    def test_a_post_is_stored_when_there_is_no_site_row(self, db_session):
        """`new_post` also reads the blocked phrases, which need no Site row either."""
        make_instance('test.piefed.local', software='piefed')
        author = make_user(make_instance('m.example'), 'alice')
        community = make_community()
        set_setting('cache_remote_images_locally', False)
        db.session.commit()
        assert db.session.get(Site, 1) is None

        post = new_post(author, community, create_activity())

        assert post is not None
        assert post.title == 'An article from somewhere else'

    def test_no_site_row_means_no_blocked_phrases(self, db_session):
        from app.utils import blocked_phrases

        assert db.session.get(Site, 1) is None
        assert blocked_phrases() == []


class TestTwoWorkersDeliveringTheSameReply:
    """A reply that another worker stored first."""

    def test_the_reply_another_worker_committed_is_returned(self, db_session):
        """Two deliveries of one reply, such as an Announce and the original, race on the unique `ap_id`. The slower one
        must return the stored row, because the caller federates it onwards.

        Storing the row first gives `new_reply` the state the slower worker finds.
        """
        make_instance('test.piefed.local', software='piefed')
        author = make_user(make_instance('m.example'), 'alice')
        community = make_community()
        make_site()
        db.session.commit()
        post = make_post(community, author, ap_id='https://m.example/p/3')
        db.session.commit()
        request_json = {'id': 'https://m.example/activities/r2',
                        'type': 'Create',
                        'object': {'id': 'https://m.example/r/2'}}
        winner = new_reply(author, post, None, 'first in', '<p>first in</p>',
                               True, None, False, False, request_json=request_json)
        db.session.commit()

        loser = new_reply(author, post, None, 'second in', '<p>second in</p>',
                              True, None, False, False, request_json=request_json)

        assert loser.id == winner.id
        assert loser.body == 'first in'
        assert PostReply.query.filter_by(ap_id='https://m.example/r/2').count() == 1
