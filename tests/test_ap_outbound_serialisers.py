"""The documents this instance sends peers for a post (a poll and an event included) and a comment: `post_to_page` and
`comment_model_to_json` in `app/activitypub/util.py`. Also `is_vote`, which recognises a vote among activities.

`post_to_page` makes the document served for a post and listed in an outbox, not the one the send task pushes. An
exception in it fails a peer's fetch, or a whole page of the outbox, while the post looks correct locally.
"""
from datetime import datetime, timedelta, timezone

import pytest
from flask import g

from app import db
from app.activitypub.util import (comment_model_to_json, is_vote, post_to_page)
from app.constants import (POST_TYPE_ARTICLE, POST_TYPE_EVENT, POST_TYPE_IMAGE,
                          POST_TYPE_LINK, POST_TYPE_POLL)
from app.models import File, Poll, PollChoice, Site, utcnow
from app.utils import ap_datetime
from tests.ap_peer_contract import DATETIME
from tests.factories import (make_community, make_community_member, make_post,
                             make_post_reply, make_user)


@pytest.fixture
def env(app, api_baseline):
    """A community, a local member as its author, and one post."""
    from types import SimpleNamespace

    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    community = make_community('probeland')
    author = api_baseline.user2
    db.session.commit()
    make_community_member(author, community)
    post = make_post(community, author, ap_id='https://test.piefed.local/p/1')
    db.session.commit()
    return SimpleNamespace(app=app, community=community, author=author,
                           post=post, baseline=api_baseline)


def a_poll(post, mode='single', end_poll='soon', choices=('yes', 'no')):
    """Turn `post` into a poll. `end_poll` is 'soon' for tomorrow, or the value to store."""
    poll = Poll(post_id=post.id, mode=mode, local_only=False,
                end_poll=utcnow() + timedelta(days=1) if end_poll == 'soon'
                else end_poll)
    db.session.add(poll)
    for order, text in enumerate(choices, start=1):
        db.session.add(PollChoice(post_id=post.id, choice_text=text,
                                  sort_order=order))
    post.type = POST_TYPE_POLL
    db.session.commit()
    return poll


class TestAPollGoingOut:
    """A poll is sent as a Question."""
    def test_a_single_choice_poll_is_a_question(self, env):
        a_poll(env.post, mode='single')
        page = post_to_page(env.post)
        assert page['type'] == 'Question'
        assert 'name' not in page
        assert [choice['name'] for choice in page['oneOf']] == ['yes', 'no']
        assert 'anyOf' not in page

    def test_a_multiple_choice_poll_uses_anyof(self, env):
        a_poll(env.post, mode='multiple')
        page = post_to_page(env.post)
        assert [choice['name'] for choice in page['anyOf']] == ['yes', 'no']
        assert 'oneOf' not in page

    def test_the_title_moves_into_the_content(self, env):
        """A Question has no `name`, so the title has to survive somewhere."""
        a_poll(env.post)
        page = post_to_page(env.post)
        assert env.post.title in page['content']

    def test_the_end_time_is_sent(self, env):
        poll = a_poll(env.post)
        page = post_to_page(env.post)
        assert page['endTime'] == poll.end_poll.isoformat() + '+00:00'
        assert DATETIME.match(page['endTime'])

    def test_each_choice_carries_its_vote_count(self, env):
        a_poll(env.post, choices=('yes',))
        choice = PollChoice.query.filter_by(post_id=env.post.id).one()
        choice.num_votes = 4
        db.session.commit()
        page = post_to_page(env.post)
        assert page['oneOf'][0]['replies']['totalItems'] == 4

    def test_the_choices_keep_their_order(self, env):
        a_poll(env.post, choices=('first', 'second', 'third'))
        page = post_to_page(env.post)
        assert [choice['name'] for choice in page['oneOf']] == \
            ['first', 'second', 'third']


class TestAPollThisInstanceCannotDescribe:
    """Such a post is sent as an ordinary Page instead of raising."""

    def test_a_poll_with_no_end_time_is_sent_as_an_ordinary_post(self, env):
        """`Poll.end_poll` is nullable, and a caller may leave it out. `new_post` refuses a Question with no endTime,
        so sending one would only make the other end drop the poll.
        """
        a_poll(env.post, end_poll=None)
        page = post_to_page(env.post)
        assert page['type'] == 'Page'
        assert page['name'] == env.post.title
        assert 'oneOf' not in page
        assert 'endTime' not in page

    def test_a_post_typed_as_a_poll_with_no_poll_row(self, env):
        env.post.type = POST_TYPE_POLL
        db.session.commit()
        page = post_to_page(env.post)
        assert page['type'] == 'Page'
        assert page['name'] == env.post.title

    def test_such_a_post_still_carries_everything_else(self, env):
        """The point of degrading rather than raising: the post is still sent."""
        env.post.type = POST_TYPE_POLL
        db.session.commit()
        page = post_to_page(env.post)
        assert page['id'] == env.post.ap_id
        assert page['name'] == env.post.title
        assert 'published' in page

    def test_who_the_post_is_attributed_to(self, env):
        """For a post it is the `ap_public_url` column; for a comment it is `public_url()`, which falls back to the
        user's url here when the column is empty. The two agree because `finalize_user_setup` fills the column at
        registration. A user without it would send posts with `attributedTo: null`.
        """
        env.author.ap_public_url = 'https://test.piefed.local/u/user2'
        db.session.commit()
        env.post.type = POST_TYPE_POLL
        db.session.commit()
        assert post_to_page(env.post)['attributedTo'] == \
            'https://test.piefed.local/u/user2'
        reply = make_post_reply(env.post, env.author, body='a comment')
        db.session.commit()
        assert comment_model_to_json(reply)['attributedTo'] == \
            env.author.public_url()


class TestTheOtherPostTypes:
    """Everything that is not a poll or an event is a Page."""
    def test_an_ordinary_post_is_a_page(self, env):
        assert post_to_page(env.post)['type'] == 'Page'

    def test_a_link_post_carries_its_url_as_an_attachment(self, env):
        env.post.type = POST_TYPE_LINK
        env.post.url = 'https://example.test/article'
        db.session.commit()
        page = post_to_page(env.post)
        assert page['attachment'] == [{'href': 'https://example.test/article',
                                       'type': 'Link'}]

    def test_an_image_post_carries_the_image(self, env):
        image = File(source_url='https://example.test/photo.png',
                     file_path='app/static/media/posts/ab/cd/photo.webp',
                     alt_text='a photo')
        db.session.add(image)
        db.session.commit()
        env.post.type = POST_TYPE_IMAGE
        env.post.image_id = image.id
        db.session.commit()
        page = post_to_page(env.post)
        assert page['attachment'][0]['type'] == 'Image'
        assert page['attachment'][0]['url'] == 'https://example.test/photo.png'
        assert page['attachment'][0]['name'] == 'a photo'
        assert page['image']['type'] == 'Image'


class TestACommentGoingOut:
    """A comment is sent as a Note, whose content says who removed it once it is deleted."""
    def test_an_ordinary_comment(self, env):
        reply = make_post_reply(env.post, env.author, body='a comment')
        reply.body_html = '<p>a comment</p>'
        db.session.commit()
        data = comment_model_to_json(reply)
        assert data['content'] == '<p>a comment</p>'
        assert data['source']['content'] == 'a comment'

    def test_an_edited_comment_says_when(self, env):
        reply = make_post_reply(env.post, env.author, body='a comment')
        reply.edited_at = utcnow()
        db.session.commit()
        assert 'updated' in comment_model_to_json(reply)

    def test_one_the_author_deleted(self, env):
        reply = make_post_reply(env.post, env.author, body='a comment')
        reply.body_html = '<p>a comment</p>'
        reply.deleted = True
        reply.deleted_by = reply.user_id
        db.session.commit()
        data = comment_model_to_json(reply)
        assert data['content'] == '<p>Deleted by author</p>'
        assert data['source']['content'] == 'Deleted by author'
        assert 'a comment' not in data['content']

    def test_one_a_moderator_deleted(self, env):
        """Who removed it is what a reader of the other instance is told."""
        moderator = make_user(env.baseline.instance_local, 'amod', local=True)
        db.session.commit()
        reply = make_post_reply(env.post, env.author, body='a comment')
        reply.body_html = '<p>a comment</p>'
        reply.deleted = True
        reply.deleted_by = moderator.id
        db.session.commit()
        data = comment_model_to_json(reply)
        assert data['content'] == '<p>Deleted by moderator</p>'
        assert data['source']['content'] == 'Deleted by moderator'

    def test_a_deleted_comment_with_no_deleter_recorded(self, env):
        """`deleted_by` is nullable, and None is not the author's id, so this reads as a moderator's removal."""
        reply = make_post_reply(env.post, env.author, body='a comment')
        reply.body_html = '<p>a comment</p>'
        reply.deleted = True
        reply.deleted_by = None
        db.session.commit()
        assert comment_model_to_json(reply)['content'] == \
            '<p>Deleted by moderator</p>'


class TestRecognisingAVote:
    """A Like or Dislike, alone or inside an Announce."""
    @pytest.mark.parametrize('activity,expected', [
        ({'type': 'Like'}, True),
        ({'type': 'Dislike'}, True),
        ({'type': 'Announce', 'object': {'type': 'Like'}}, True),
        ({'type': 'Announce', 'object': {'type': 'Dislike'}}, True),
        ({'type': 'Announce', 'object': {'type': 'Create'}}, False),
        ({'type': 'Announce', 'object': 'https://peer.test/like/1'}, False),
        ({'type': 'Announce', 'object': {}}, False),
        ({'type': 'Announce'}, False),
        ({'type': 'Create'}, False),
        ({'type': 'Undo', 'object': {'type': 'Like'}}, False),
        ({}, False),
        ({'type': None}, False),
        ({'type': 5}, False),
    ])
    def test_what_counts_as_a_vote(self, activity, expected):
        assert is_vote(activity) is expected

    def test_it_never_raises(self):
        """`is_vote` reads a peer's activity, so no shape of it may raise."""
        for activity in (None, [], 'a string', 5, {'type': 'Announce', 'object': 5},
                         {'type': 'Announce', 'object': []}):
            assert is_vote(activity) is False


class TestAnEventGoingOut:
    """Both times and the timezone of an Event are nullable, and a missing one must not raise."""

    def an_event(self, post, start='soon', end='later', timezone='Europe/London'):
        """Turn `post` into an event. `start` and `end` default to the next two days, or are the values to store."""
        from app.models import Event

        event = Event(post_id=post.id, timezone=timezone,
                      start=utcnow() + timedelta(days=1) if start == 'soon' else start,
                      end=utcnow() + timedelta(days=2) if end == 'later' else end)
        db.session.add(event)
        post.type = POST_TYPE_EVENT
        db.session.commit()
        return event

    def test_an_event_with_both_times(self, env):
        event = self.an_event(env.post)
        page = post_to_page(env.post)
        assert page['type'] == 'Event'
        assert page['startTime'].startswith(event.start.strftime('%Y-%m-%d'))
        assert page['endTime'].startswith(event.end.strftime('%Y-%m-%d'))
        assert page['timezone'] == 'Europe/London'

    def test_an_event_with_no_end_time(self, env):
        """An end time is optional: `new_post` takes an event without one."""
        self.an_event(env.post, end=None)
        page = post_to_page(env.post)
        assert page['type'] == 'Event'
        assert 'startTime' in page
        assert 'endTime' not in page

    def test_an_event_with_no_start_time_is_sent_as_an_ordinary_post(self, env):
        """`Event.start` is set only when the caller supplied one."""
        self.an_event(env.post, start=None)
        page = post_to_page(env.post)
        assert page['type'] == 'Page'
        assert page['name'] == env.post.title
        assert 'startTime' not in page
        assert 'endTime' not in page

    def test_an_events_more_info_url_is_an_extra_link_attachment(self, env):
        event = self.an_event(env.post)
        event.more_info_url = 'https://info.example/event'
        db.session.commit()

        page = post_to_page(env.post)

        assert {'type': 'Link', 'href': 'https://info.example/event', 'name': 'More info'} in page['attachment']

    def test_a_post_typed_as_an_event_with_no_event_row(self, env):
        env.post.type = POST_TYPE_EVENT
        db.session.commit()
        page = post_to_page(env.post)
        assert page['type'] == 'Page'
        assert page['name'] == env.post.title

    def test_such_a_post_is_still_sent(self, env):
        env.post.type = POST_TYPE_EVENT
        db.session.commit()
        page = post_to_page(env.post)
        assert page['id'] == env.post.ap_id
        assert 'published' in page

    def test_an_event_with_no_timezone(self, env):
        """`Event.timezone` is nullable. A property the event does not have is left out, not sent as a null."""
        self.an_event(env.post, timezone=None)
        page = post_to_page(env.post)
        assert page['type'] == 'Event'
        assert 'timezone' not in page
        event_keys = ('timezone', 'maximumAttendeeCapacity', 'participantCount', 'onlineLink', 'joinMode',
                      'externalParticipationUrl', 'anonymousParticipation', 'isOnline', 'buyTicketsLink',
                      'feeCurrency', 'feeAmount', 'location')
        assert [key for key in event_keys if key in page and page[key] is None] == []


class TestTheDateFormat:
    """`ap_datetime` must add exactly one offset: RFC 3339 parsers, such as Lemmy's, refuse '...+00:00+00:00'. Naive
    datetimes are UTC here (utcnow).
    """

    @pytest.mark.parametrize('moment, expected', [
        (datetime(2026, 12, 12, 9, 30, 5), '2026-12-12T09:30:05+00:00'),
        (datetime(2026, 12, 12, 9, 30, 5, 120000), '2026-12-12T09:30:05.120000+00:00'),
        (datetime(2026, 12, 12, 9, 30, 5, tzinfo=timezone.utc), '2026-12-12T09:30:05+00:00'),
        (datetime(2026, 12, 12, 11, 30, 5, tzinfo=timezone(timedelta(hours=2))), '2026-12-12T09:30:05+00:00'),
    ], ids=['naive', 'naive-fraction', 'aware-utc', 'aware-offset'])
    def test_ap_datetime_is_one_rfc_3339_utc_time(self, moment, expected):
        assert ap_datetime(moment) == expected
        assert DATETIME.match(ap_datetime(moment))
