"""The later branches of `new_post` for a Create from a peer: mentions, polls, events, videos, the language and the AI
check.

The rule throughout: a field the peer sent that cannot be read costs that field, never the post. A value of the wrong
type or length would otherwise raise, or fail at the commit and take the whole transaction with it. `new_reply` has the
same AI check, so it is tested here too.
"""
import json
from unittest.mock import ANY

import httpx
import pytest
from flask import current_app, g

import app as app_pkg
from app import db
from app.constants import POST_TYPE_ARTICLE, POST_TYPE_POLL
from app.models import Notification, Poll, PollChoice, Post, PostReply, Site, User, UserBlock
from app.ap_values import parse_ap_timestamp
from app.shared.new_content import new_post, new_reply
from tests.factories import (make_community, make_community_member, make_user)
from tests.two_domains import register_local_only_onion

AUTHOR = 'https://remote.test/u/someone'
PUBLIC = 'https://www.w3.org/ns/activitystreams#Public'


def an_activity(**overrides):
    """A peer's Create of a Page; `overrides` replace or add keys of the object."""
    obj = {'id': f'https://remote.test/p/{abs(hash(str(sorted(overrides)))) % 100000}',
           'type': 'Page', 'name': 'a post', 'attributedTo': AUTHOR,
           'to': [PUBLIC], 'published': '2026-01-01T00:00:00Z'}
    obj.update(overrides)
    return {'id': 'https://remote.test/c/1', 'type': 'Create', 'to': [PUBLIC],
            'object': obj}


def new(env, **overrides):
    """`new_post` from the remote author in the test community, with `overrides` on the object."""
    return new_post(env.author, env.community, an_activity(**overrides))


class TestAPostThatMentionsSomebodyHere:
    """Who a peer's Mention notifies."""

    def a_mention(self, href, **extra):
        tag = {'type': 'Mention', 'href': href}
        tag.update(extra)
        return [tag]

    def test_the_post_arrives(self, models_post_new_branches_env):
        post = new(models_post_new_branches_env, tag=self.a_mention(models_post_new_branches_env.local.ap_profile_id))
        assert post is not None
        assert post.title == 'a post'

    def test_the_mentioned_user_is_notified(self, models_post_new_branches_env):
        post = new(models_post_new_branches_env, tag=self.a_mention(models_post_new_branches_env.local.ap_profile_id))
        notification = Notification.query.filter_by(user_id=models_post_new_branches_env.local.id).one()
        assert str(post.id) in notification.url
        assert notification.author_id == models_post_new_branches_env.author.id

    def test_their_unread_count_goes_up(self, models_post_new_branches_env):
        before = models_post_new_branches_env.local.unread_notifications
        new(models_post_new_branches_env, tag=self.a_mention(models_post_new_branches_env.local.ap_profile_id))
        db.session.refresh(models_post_new_branches_env.local)
        assert models_post_new_branches_env.local.unread_notifications == before + 1

    def test_the_notification_names_the_author(self, models_post_new_branches_env):
        new(models_post_new_branches_env, tag=self.a_mention(models_post_new_branches_env.local.ap_profile_id))
        notification = Notification.query.filter_by(user_id=models_post_new_branches_env.local.id).one()
        assert notification.targets['author_user_name'] == 'someone@remote.test'

    def test_a_mention_whose_path_is_in_another_case_still_finds_them(self, models_post_new_branches_env):
        """The lookup is by lower-cased `ap_profile_id`, so a path in another case still matches."""
        profile = models_post_new_branches_env.local.ap_profile_id
        server = current_app.config['SERVER_URL']
        post = new(models_post_new_branches_env, tag=self.a_mention(
            server + profile[len(server):].upper()))
        assert post is not None
        assert Notification.query.filter_by(user_id=models_post_new_branches_env.local.id).count() == 1

    def test_a_mention_whose_host_is_uppercased_is_matched(self, models_post_new_branches_env):
        """A URL's scheme and host ignore case, so the check that a mention names a domain of ours compares domains, not
        a prefix of the string.
        """
        post = new(models_post_new_branches_env, tag=self.a_mention(models_post_new_branches_env.local.ap_profile_id.upper()))
        assert post is not None
        assert Notification.query.filter_by(user_id=models_post_new_branches_env.local.id).count() == 1

    def test_a_mention_of_a_local_only_domains_account_is_not_matched(self, models_post_new_branches_env):
        """An onion account is local and its `ap_profile_id` equals the href, so only the guard keeps the mention from
        notifying: a local-only domain is not one a peer may name.
        """
        onion = register_local_only_onion()
        models_post_new_branches_env.local.ap_profile_id = f'{onion}/u/{models_post_new_branches_env.local.user_name}'
        db.session.commit()
        post = new(models_post_new_branches_env, tag=self.a_mention(models_post_new_branches_env.local.ap_profile_id))
        assert post is not None
        assert Notification.query.filter_by(user_id=models_post_new_branches_env.local.id).count() == 0

    def test_somebody_who_has_blocked_the_author_is_not_notified(self, models_post_new_branches_env):
        db.session.add(UserBlock(blocker_id=models_post_new_branches_env.local.id,
                                 blocked_id=models_post_new_branches_env.author.id))
        db.session.commit()
        post = new(models_post_new_branches_env, tag=self.a_mention(models_post_new_branches_env.local.ap_profile_id))
        assert post is not None
        assert Notification.query.filter_by(user_id=models_post_new_branches_env.local.id).count() == 0

    def test_a_mention_of_somebody_who_is_not_here(self, models_post_new_branches_env):
        post = new(models_post_new_branches_env, tag=self.a_mention(
            f"{current_app.config['SERVER_URL']}/u/nobody"))
        assert post is not None
        assert Notification.query.count() == 0

    def test_a_mention_of_a_remote_actor_is_not_ours_to_notify(self, models_post_new_branches_env):
        post = new(models_post_new_branches_env, tag=self.a_mention('https://other.test/u/bob'))
        assert post is not None
        assert Notification.query.count() == 0

    def test_a_mention_with_no_href(self, models_post_new_branches_env):
        post = new(models_post_new_branches_env, tag=[{'type': 'Mention'}])
        assert post is not None

    def test_a_mention_whose_href_is_not_a_string(self, models_post_new_branches_env):
        post = new(models_post_new_branches_env, tag=[{'type': 'Mention', 'href': 5}])
        assert post is not None

    def test_two_mentions_notify_both(self, models_post_new_branches_env):
        second = make_user(models_post_new_branches_env.baseline.instance_local, 'another', local=True)
        second.ap_profile_id = f"{current_app.config['SERVER_URL']}/u/another"
        db.session.commit()
        new(models_post_new_branches_env, tag=[{'type': 'Mention', 'href': models_post_new_branches_env.local.ap_profile_id},
                      {'type': 'Mention', 'href': second.ap_profile_id}])
        assert Notification.query.count() == 2

    def test_a_tag_list_that_is_not_a_list(self, models_post_new_branches_env):
        assert new(models_post_new_branches_env, tag={'type': 'Mention'}) is not None


class TestAQuestionFromAPeer:
    """Which Questions become polls, and which stay ordinary posts."""

    WELL_FORMED = {'type': 'Question', 'endTime': '2026-02-01T00:00:00Z'}

    def test_a_single_choice_poll(self, models_post_new_branches_env):
        post = new(models_post_new_branches_env, **self.WELL_FORMED,
                   oneOf=[{'name': 'yes'}, {'name': 'no'}])
        assert post.type == POST_TYPE_POLL
        poll = Poll.query.filter_by(post_id=post.id).one()
        assert poll.mode == 'single'
        assert [choice.choice_text for choice
                in PollChoice.query.filter_by(post_id=post.id)
                .order_by(PollChoice.sort_order)] == ['yes', 'no']

    def test_a_multiple_choice_poll(self, models_post_new_branches_env):
        post = new(models_post_new_branches_env, **self.WELL_FORMED, anyOf=[{'name': 'yes'}])
        assert Poll.query.filter_by(post_id=post.id).one().mode == 'multiple'

    def test_the_end_time_is_stored_as_a_moment(self, models_post_new_branches_env):
        post = new(models_post_new_branches_env, **self.WELL_FORMED, oneOf=[{'name': 'yes'}])
        poll = Poll.query.filter_by(post_id=post.id).one()
        assert poll.end_poll.year == 2026
        assert poll.end_poll.month == 2

    @pytest.mark.parametrize('overrides,reason', [
        ({'type': 'Question', 'oneOf': [{'name': 'yes'}]}, 'no endTime'),
        ({'type': 'Question', 'endTime': 'not a date',
          'oneOf': [{'name': 'yes'}]}, 'an endTime that is not a date'),
        ({'type': 'Question', 'endTime': 5, 'oneOf': [{'name': 'yes'}]},
         'an endTime that is not a string'),
        ({'type': 'Question', 'endTime': '2026-02-01T00:00:00Z'},
         'neither oneOf nor anyOf'),
        ({'type': 'Question', 'endTime': '2026-02-01T00:00:00Z', 'oneOf': [{}]},
         'a choice with no name'),
        ({'type': 'Question', 'endTime': '2026-02-01T00:00:00Z', 'oneOf': []},
         'an empty choice list'),
        ({'type': 'Question', 'endTime': '2026-02-01T00:00:00Z',
          'oneOf': 'yes'}, 'choices that are not a list'),
        ({'type': 'Question', 'endTime': '2026-02-01T00:00:00Z',
          'oneOf': [{'name': '   '}]}, 'a choice named only spaces'),
        ({'type': 'Question', 'endTime': '2026-02-01T00:00:00Z',
          'oneOf': [{'name': 5}]}, 'a choice whose name is a number'),
    ])
    def test_a_question_it_cannot_read_still_lands_as_a_post(self, models_post_new_branches_env,
                                                            overrides, reason):
        """It stays an ordinary post rather than becoming a poll with nothing in it."""
        post = new(models_post_new_branches_env, **overrides)
        assert post is not None, reason
        assert post.type == POST_TYPE_ARTICLE
        assert Poll.query.filter_by(post_id=post.id).count() == 0
        assert PollChoice.query.filter_by(post_id=post.id).count() == 0

    def test_choices_given_as_bare_strings_are_taken(self, models_post_new_branches_env):
        """Deliberately lenient: a list of strings names the choices as clearly as a list of objects."""
        post = new(models_post_new_branches_env, **self.WELL_FORMED, oneOf=['yes', 'no'])
        assert post.type == POST_TYPE_POLL
        assert [choice.choice_text for choice
                in PollChoice.query.filter_by(post_id=post.id)
                .order_by(PollChoice.sort_order)] == ['yes', 'no']

    def test_the_unusable_choices_in_a_mixed_list_are_skipped(self, models_post_new_branches_env):
        post = new(models_post_new_branches_env, **self.WELL_FORMED,
                   oneOf=[{'name': 'yes'}, {}, 5, {'name': 'no'}])
        assert [choice.choice_text for choice
                in PollChoice.query.filter_by(post_id=post.id)
                .order_by(PollChoice.sort_order)] == ['yes', 'no']

    def test_the_sort_order_has_no_gaps(self, models_post_new_branches_env):
        """The order numbers the choices kept, not those that arrived, so a skipped one leaves no hole."""
        post = new(models_post_new_branches_env, **self.WELL_FORMED,
                   oneOf=[{}, {'name': 'yes'}, {}, {'name': 'no'}])
        assert sorted(choice.sort_order for choice
                      in PollChoice.query.filter_by(post_id=post.id)) == [1, 2]

    def test_a_poll_that_has_already_closed_is_still_a_poll(self, models_post_new_branches_env):
        """Unlike a ban's expiry, an end time in the past is meaningful here."""
        post = new(models_post_new_branches_env, type='Question', endTime='2020-01-01T00:00:00Z',
                   oneOf=[{'name': 'yes'}])
        assert post.type == POST_TYPE_POLL


class TestTheEndTimeParser:
    """`parse_ap_timestamp`, which gives a naive UTC datetime or None."""
    @pytest.mark.parametrize('value', [
        '2026-02-01T00:00:00Z',
        '2026-02-01T00:00:00+00:00',
        '2026-02-01T00:00:00',
        '2026-02-01',
    ])
    def test_a_shape_it_reads(self, value):
        assert parse_ap_timestamp(value) is not None

    @pytest.mark.parametrize('value', [
        'not a date', '', None, 5, [], {}, '2026-13-45T99:99:99Z', 'Z',
    ])
    def test_a_shape_it_refuses(self, value):
        assert parse_ap_timestamp(value) is None

    def test_it_never_raises(self):
        for value in (object(), b'2026-02-01', ['2026-02-01'], {'a': 1}, 0, -1):
            assert parse_ap_timestamp(value) is None

    def test_an_offset_is_converted_to_utc_and_dropped(self):
        """Asserted on the return value, not through the database. `Poll.end_poll` has no time zone, so an aware
        datetime would be converted by the database session's own TimeZone; that is UTC here, and would hide a missing
        conversion.
        """
        from datetime import datetime as real_datetime

        converted = parse_ap_timestamp('2027-01-01T12:00:00+05:00')
        assert converted == real_datetime(2027, 1, 1, 7, 0)
        assert converted.tzinfo is None

    def test_utc_and_a_naive_string_agree(self):
        from datetime import datetime as real_datetime

        for value in ('2027-01-01T12:00:00+00:00', '2027-01-01T12:00:00Z',
                      '2027-01-01T12:00:00'):
            parsed = parse_ap_timestamp(value)
            assert parsed == real_datetime(2027, 1, 1, 12, 0), value
            assert parsed.tzinfo is None, value

    def test_a_negative_offset_moves_the_other_way(self):
        from datetime import datetime as real_datetime

        assert parse_ap_timestamp('2027-01-01T12:00:00-05:00') == \
            real_datetime(2027, 1, 1, 17, 0)


class TestTheAiCheck:
    """The operator's AI detector is still a document from somewhere else, so its answer is checked."""

    @pytest.fixture
    def configured(self, models_post_new_branches_env, monkeypatch):
        """A detector is set up, and the author is new enough to be checked."""
        monkeypatch.setitem(current_app.config, 'DETECT_AI_ENDPOINT',
                            'https://ai.example/check')
        models_post_new_branches_env.author.created = current_app.config and __import__(
            'app.models', fromlist=['utcnow']).utcnow()
        db.session.commit()
        return models_post_new_branches_env

    def body(self):
        return {'name': 'a post', 'content': 'x' * 300}

    def _answer(self, http_mock, payload=None, text=None, status=200):
        """The detector answers with `payload` as JSON, or with `text` as it is."""
        route = 'https://ai.example/check'
        if text is not None:
            return http_mock.get(url__startswith=route).mock(
                return_value=httpx.Response(status, text=text))
        return http_mock.get(url__startswith=route).mock(
            return_value=httpx.Response(status, json=payload))

    def test_a_verdict_of_ai_marks_the_post(self, configured, http_mock):
        self._answer(http_mock, {'confidence': 0.9, 'detection_result': 'ai'})
        post = new(configured, **self.body())
        assert post.ai_generated is True

    def test_a_verdict_of_human_does_not(self, configured, http_mock):
        self._answer(http_mock, {'confidence': 0.9, 'detection_result': 'human'})
        post = new(configured, **self.body())
        assert post.ai_generated is False

    def test_a_confidence_below_the_threshold_is_ignored(self, configured,
                                                         http_mock):
        self._answer(http_mock, {'confidence': 0.5, 'detection_result': 'ai'})
        post = new(configured, **self.body())
        assert post.ai_generated is False

    @pytest.mark.parametrize('payload', [
        {}, {'confidence': 0.9}, {'detection_result': 'ai'},
        {'confidence': 'high', 'detection_result': 'ai'},
        {'confidence': None, 'detection_result': 'ai'},
        {'error': 'quota exceeded'},
        [], 'a string', 5,
    ])
    def test_an_answer_it_cannot_read_still_lands_the_post(self, configured,
                                                          http_mock, payload):
        self._answer(http_mock, payload)
        post = new(configured, **self.body())
        assert post is not None
        assert post.ai_generated is False

    def test_a_body_that_is_not_json_at_all(self, configured, http_mock):
        self._answer(http_mock, text='<html>gateway timeout</html>')
        post = new(configured, **self.body())
        assert post is not None
        assert post.ai_generated is False

    def test_a_failure_status_is_not_read(self, configured, http_mock):
        self._answer(http_mock, {'confidence': 0.9, 'detection_result': 'ai'},
                     status=500)
        post = new(configured, **self.body())
        assert post.ai_generated is False


class TestTheVerdictReader:
    """`ai_verdict` on its own."""

    class _Response:
        """A detector's response: `json()` gives the payload, or raises as httpx does for a body that is not JSON."""
        def __init__(self, payload=None, raises=False):
            self._payload = payload
            self._raises = raises

        def json(self):
            if self._raises:
                raise ValueError('not json')
            return self._payload

    def test_a_usable_answer(self):
        from app.models import ai_verdict
        assert ai_verdict(self._Response({'confidence': 0.9,
                                          'detection_result': 'ai'})) == \
            ('ai', 0.9)

    def test_an_integer_confidence(self):
        from app.models import ai_verdict
        assert ai_verdict(self._Response({'confidence': 1,
                                          'detection_result': 'human'})) == \
            ('human', 1)

    @pytest.mark.parametrize('payload', [
        {}, {'confidence': 0.9}, {'detection_result': 'ai'},
        {'confidence': 'high', 'detection_result': 'ai'},
        {'confidence': None, 'detection_result': 'ai'},
        {'confidence': 0.9, 'detection_result': None},
        {'confidence': 0.9, 'detection_result': 5},
        [], 'a string', 5, None,
    ])
    def test_an_answer_it_refuses(self, payload):
        from app.models import ai_verdict
        assert ai_verdict(self._Response(payload)) is None

    def test_a_confidence_of_true_is_not_certainty(self):
        """`True` is an int in Python and greater than any threshold, so a boolean would read as a confident verdict."""
        from app.models import ai_verdict
        assert ai_verdict(self._Response({'confidence': True,
                                          'detection_result': 'ai'})) is None

    def test_a_body_that_is_not_json(self):
        from app.models import ai_verdict
        assert ai_verdict(self._Response(raises=True)) is None


class TestTheSameCheckOnAComment:
    """`new_reply` runs the same check."""

    @pytest.fixture
    def configured(self, models_post_new_branches_env, monkeypatch):
        """A detector is set up, and the author is new enough to be checked."""
        from app.models import utcnow
        monkeypatch.setitem(current_app.config, 'DETECT_AI_ENDPOINT',
                            'https://ai.example/check')
        models_post_new_branches_env.author.created = utcnow()
        db.session.commit()
        return models_post_new_branches_env

    def _answer(self, http_mock, payload=None, text=None):
        """The detector answers with `payload` as JSON, or with `text` as it is."""
        if text is not None:
            return http_mock.get(url__startswith='https://ai.example/check').mock(
                return_value=httpx.Response(200, text=text))
        return http_mock.get(url__startswith='https://ai.example/check').mock(
            return_value=httpx.Response(200, json=payload))

    def a_reply(self, models_post_new_branches_env):
        """A reply long enough to be checked, as a peer's Note."""
        from app.models import PostReply
        post = new(models_post_new_branches_env, name='a post')
        return new_reply(models_post_new_branches_env.author, post, in_reply_to=None, body='x' * 300,
                             body_html='<p>' + 'x' * 300 + '</p>',
                             notify_author=False, language_id=None,
                             distinguished=False, answer=None,
                             request_json={'id': 'https://remote.test/c/2',
                                           'object': {
                                 'id': 'https://remote.test/r/1',
                                 'type': 'Note',
                                 'attributedTo': AUTHOR,
                                 'to': [PUBLIC],
                                 'inReplyTo': post.ap_id,
                                 'content': 'x' * 300}})

    @pytest.mark.parametrize('payload', [
        {}, {'confidence': 0.9}, {'confidence': 'high', 'detection_result': 'ai'},
        [], 'a string',
    ])
    def test_an_answer_it_cannot_read_still_lands_the_comment(self, configured,
                                                             http_mock, payload, ai_tally):
        self._answer(http_mock, payload)
        reply = self.a_reply(configured)
        assert db.session.get(PostReply, reply.id) is not None
        assert self.detections(ai_tally) == []

    def test_a_body_that_is_not_json(self, configured, http_mock, ai_tally):
        self._answer(http_mock, text='<html>gateway timeout</html>')
        reply = self.a_reply(configured)
        assert db.session.get(PostReply, reply.id) is not None
        assert self.detections(ai_tally) == []

    def test_a_usable_answer_is_recorded(self, configured, http_mock, ai_tally):
        """A comment has no `ai_generated` column: the verdict goes to the author's 24-hour tally
        (`recent_ai_detections`), which is what a streak of them is judged on.
        """
        self._answer(http_mock, {'confidence': 0.9, 'detection_result': 'ai'})
        reply = self.a_reply(configured)
        assert self.detections(ai_tally) == [
            {'reply_id': reply.id, 'detection': 'ai', 'confidence': 0.9, 'timestamp': ANY}]

    @pytest.fixture
    def ai_tally(self, configured):
        """The author's tally key in the main Redis, emptied first: ids restart at 1 in every test, so an earlier test's
        author may have left entries under the same key.
        """
        key = f'ai_detection:user:{configured.author.id}'
        app_pkg.redis_client.delete(key)
        yield key
        app_pkg.redis_client.delete(key)

    @staticmethod
    def detections(key):
        """The entries in the tally at `key`."""
        return [json.loads(entry) for entry in app_pkg.redis_client.zrange(key, 0, -1)]


class TestAPostWithNoBodyAtAll:
    """The check looks at the body's length, and a link or image post may have no body. Only an instance with a detector
    set up gets that far.
    """

    @pytest.fixture
    def configured(self, models_post_new_branches_env, monkeypatch):
        """A detector is set up, and the author is new enough to be checked."""
        from app.models import utcnow
        monkeypatch.setitem(current_app.config, 'DETECT_AI_ENDPOINT',
                            'https://ai.example/check')
        models_post_new_branches_env.author.created = utcnow()
        db.session.commit()
        return models_post_new_branches_env

    def test_a_post_with_no_body_still_arrives(self, configured):
        post = new(configured, name='a title and nothing else')
        assert post is not None
        assert post.body is None or post.body == ''

    def test_a_post_with_a_short_body_still_arrives(self, configured):
        post = new(configured, name='a post', content='too short to check')
        assert post is not None

    def test_the_check_is_not_run_for_a_body_that_is_too_short(self, configured,
                                                              http_mock):
        """No route is registered, so reaching the endpoint would raise."""
        assert new(configured, name='a post', content='short') is not None
        assert len(http_mock.calls) == 0

    def test_a_comment_with_no_body_is_the_same_shape(self, configured):
        """`new_reply` has its own copy of the length check."""
        from app.models import PostReply

        post = new(configured, name='a post')
        reply = new_reply(configured.author, post, in_reply_to=None, body=None,
                              body_html='', notify_author=False, language_id=None,
                              distinguished=False, answer=None,
                              request_json={'id': 'https://remote.test/c/3',
                                            'object': {
                                                'id': 'https://remote.test/r/2',
                                                'type': 'Note',
                                                'attributedTo': AUTHOR,
                                                'to': [PUBLIC],
                                                'inReplyTo': post.ap_id,
                                                'content': ''}})
        assert reply is not None

    def test_an_instance_with_no_endpoint_configured_never_looks(self, models_post_new_branches_env,
                                                                 http_mock):
        """Shows that it is the length check, not a missing setting, that the tests above rely on."""
        from app.models import utcnow
        models_post_new_branches_env.author.created = utcnow()
        db.session.commit()
        assert new(models_post_new_branches_env, name='a post', content='x' * 300) is not None
        assert len(http_mock.calls) == 0


class TestACommentWhoseBodyIsNull:
    """A peer's `source.content` may be null, which reaches `new_reply` as a body of None."""

    def test_the_helpers_refuse_a_body_that_is_not_a_string(self):
        from app.utils import (reply_is_just_link_to_gif_reaction,
                               reply_is_low_effort)

        for value in (None, 5, [], {}, b'bytes'):
            assert reply_is_just_link_to_gif_reaction(value) is False
            assert reply_is_low_effort(value) is False

    def test_they_still_recognise_what_they_are_for(self):
        from app.utils import (reply_is_just_link_to_gif_reaction,
                               reply_is_low_effort)

        assert reply_is_just_link_to_gif_reaction(
            '  https://media.tenor.com/abc.gif ') is True
        assert reply_is_just_link_to_gif_reaction('a real comment') is False
        assert reply_is_low_effort('  This. ') is True
        assert reply_is_low_effort('a real comment') is False

    def test_a_comment_with_a_null_source_content_still_lands(self, models_post_new_branches_env):
        from app.shared.post_notices import notify_about_post_reply  # noqa: F401
        from app.models import PostReply

        post = new(models_post_new_branches_env, name='a post')
        reply = new_reply(models_post_new_branches_env.author, post, in_reply_to=None, body=None,
                              body_html='', notify_author=False, language_id=None,
                              distinguished=False, answer=None,
                              request_json={'id': 'https://remote.test/c/9',
                                            'object': {
                                                'id': 'https://remote.test/r/9',
                                                'type': 'Note',
                                                'attributedTo': AUTHOR,
                                                'to': [PUBLIC],
                                                'inReplyTo': post.ap_id,
                                                'source': {'content': None}}})
        assert reply is not None
        assert reply.post_id == post.id


class TestTheAuthorTheNotificationNames:
    """The `author is None` guard. A foreign key stands behind `post.user_id`, so the database cannot produce a missing
    author; the test simulates one at the session.
    """

    def test_a_notification_is_not_written_without_an_author(self, models_post_new_branches_env,
                                                             monkeypatch):
        from app import db as real_db

        original_get = real_db.session.get

        def get_without_the_author(model, identity, *args, **keywords):
            if model is User and identity == models_post_new_branches_env.author.id:
                return None
            return original_get(model, identity, *args, **keywords)

        post = None
        monkeypatch.setattr(real_db.session, 'get', get_without_the_author)
        post = new(models_post_new_branches_env, tag=[{'type': 'Mention',
                              'href': models_post_new_branches_env.local.ap_profile_id}])
        monkeypatch.undo()

        assert post is not None
        assert Notification.query.filter_by(user_id=models_post_new_branches_env.local.id).count() == 0


class TestAnEventFromAPeer:
    """Which Events a peer's document makes, and what each field becomes when it is missing or unusable. All but
    `startTime` are optional.
    """

    MINIMAL = {'type': 'Event', 'startTime': '2026-06-01T18:00:00Z'}

    def test_an_event_with_only_a_start_time(self, models_post_new_branches_env):
        from app.constants import POST_TYPE_EVENT
        from app.models import Event

        post = new(models_post_new_branches_env, **self.MINIMAL)
        assert post is not None
        assert post.type == POST_TYPE_EVENT
        event = Event.query.filter_by(post_id=post.id).one()
        assert event.start.year == 2026
        assert event.end is None

    def test_a_full_event(self, models_post_new_branches_env):
        from app.models import Event

        post = new(models_post_new_branches_env, type='Event', startTime='2026-06-01T18:00:00Z',
                   endTime='2026-06-01T20:00:00Z', timezone='Europe/London',
                   maximumAttendeeCapacity=50, participantCount=3,
                   onlineLink='https://meet.example/x', joinMode='free',
                   externalParticipationUrl='https://rsvp.example/x',
                   anonymousParticipation=True, isOnline=True,
                   buyTicketsLink='https://tickets.example/x',
                   feeCurrency='GBP', feeAmount=12.5,
                   location={'type': 'Place', 'name': 'a hall'})
        event = Event.query.filter_by(post_id=post.id).one()
        assert event.end.hour == 20
        assert event.timezone == 'Europe/London'
        assert event.max_attendees == 50
        assert event.participant_count == 3
        assert event.online_link == 'https://meet.example/x'
        assert event.join_mode == 'free'
        assert event.anonymous_participation is True
        assert event.online is True
        assert event.event_fee_currency == 'GBP'
        assert event.event_fee_amount == 12.5
        assert event.location == {'type': 'Place', 'name': 'a hall'}

    @pytest.mark.parametrize('key', [
        'endTime', 'timezone', 'maximumAttendeeCapacity', 'participantCount',
        'onlineLink', 'joinMode', 'externalParticipationUrl',
        'anonymousParticipation', 'isOnline', 'buyTicketsLink', 'feeCurrency',
        'feeAmount', 'location',
    ])
    def test_an_event_missing_one_optional_key(self, models_post_new_branches_env, key):
        from app.constants import POST_TYPE_EVENT

        full = {'type': 'Event', 'startTime': '2026-06-01T18:00:00Z',
                'endTime': '2026-06-01T20:00:00Z', 'timezone': 'UTC',
                'maximumAttendeeCapacity': 10, 'participantCount': 1,
                'onlineLink': 'https://meet.example/x', 'joinMode': 'free',
                'externalParticipationUrl': 'https://rsvp.example/x',
                'anonymousParticipation': False, 'isOnline': False,
                'buyTicketsLink': 'https://tickets.example/x',
                'feeCurrency': 'GBP', 'feeAmount': 1,
                'location': {'type': 'Place'}}
        del full[key]
        post = new(models_post_new_branches_env, **full)
        assert post is not None
        assert post.type == POST_TYPE_EVENT

    def test_an_event_with_no_start_time_stays_an_ordinary_post(self, models_post_new_branches_env):
        """Without a start there is no event to record, and the post is worth more than the field."""
        from app.constants import POST_TYPE_ARTICLE
        from app.models import Event

        post = new(models_post_new_branches_env, type='Event', endTime='2026-06-01T20:00:00Z')
        assert post is not None
        assert post.type == POST_TYPE_ARTICLE
        assert Event.query.filter_by(post_id=post.id).count() == 0

    @pytest.mark.parametrize('start', ['not a date', '', None, 5, [],
                                       '2026-13-45T99:99:99Z'])
    def test_a_start_time_that_is_not_a_date(self, models_post_new_branches_env, start):
        """In a DateTime column it would be an error at the commit, which loses the post."""
        from app.constants import POST_TYPE_ARTICLE

        post = new(models_post_new_branches_env, type='Event', startTime=start)
        assert post is not None
        assert post.type == POST_TYPE_ARTICLE

    def test_an_end_time_that_is_not_a_date_is_simply_absent(self, models_post_new_branches_env):
        from app.models import Event

        post = new(models_post_new_branches_env, type='Event', startTime='2026-06-01T18:00:00Z',
                   endTime='whenever')
        assert Event.query.filter_by(post_id=post.id).one().end is None

    @pytest.mark.parametrize('value', ['ten', None, [], {}, True])
    def test_a_capacity_that_is_not_a_number(self, models_post_new_branches_env, value):
        """The columns are Integer and Float, so a list there would be an error at the commit."""
        from app.models import Event

        post = new(models_post_new_branches_env, type='Event', startTime='2026-06-01T18:00:00Z',
                   maximumAttendeeCapacity=value, feeAmount=value)
        event = Event.query.filter_by(post_id=post.id).one()
        assert event.max_attendees == 0
        assert event.event_fee_amount == 0

    @pytest.mark.parametrize('value', [5, [], {}, True, ''])
    def test_a_link_that_is_not_text(self, models_post_new_branches_env, value):
        from app.models import Event

        post = new(models_post_new_branches_env, type='Event', startTime='2026-06-01T18:00:00Z',
                   onlineLink=value, buyTicketsLink=value, timezone=value)
        event = Event.query.filter_by(post_id=post.id).one()
        assert event.online_link is None
        assert event.buy_tickets_link is None

    def test_a_join_mode_that_is_not_text_falls_back_to_free(self, models_post_new_branches_env):
        from app.models import Event

        post = new(models_post_new_branches_env, type='Event', startTime='2026-06-01T18:00:00Z',
                   joinMode=5)
        assert Event.query.filter_by(post_id=post.id).one().join_mode == 'free'

    @pytest.mark.parametrize('value', ['a hall', 5, True])
    def test_a_location_that_is_not_an_object(self, models_post_new_branches_env, value):
        """The column is JSON and would take a bare string, but its readers expect the vocabulary's Place object."""
        from app.models import Event

        post = new(models_post_new_branches_env, type='Event', startTime='2026-06-01T18:00:00Z',
                   location=value)
        assert Event.query.filter_by(post_id=post.id).one().location is None

    def test_a_location_given_as_a_list_is_kept(self, models_post_new_branches_env):
        from app.models import Event

        post = new(models_post_new_branches_env, type='Event', startTime='2026-06-01T18:00:00Z',
                   location=[{'type': 'Place'}])
        assert Event.query.filter_by(post_id=post.id).one().location == \
            [{'type': 'Place'}]

    @pytest.mark.parametrize('key,limit', [('timezone', 30),
                                           ('onlineLink', 1024),
                                           ('externalParticipationUrl', 1024),
                                           ('buyTicketsLink', 1024),
                                           ('feeCurrency', 4),
                                           ('joinMode', 10)])
    def test_a_value_longer_than_its_column(self, models_post_new_branches_env, key, limit):
        """Each string is cut to the width of its column: a longer one would be an error at the commit."""
        from app.models import Event

        post = new(models_post_new_branches_env, type='Event', startTime='2026-06-01T18:00:00Z',
                   **{key: 'z' * 4000})
        assert post is not None
        event = Event.query.filter_by(post_id=post.id).one()
        for value in (event.timezone, event.online_link,
                      event.external_participation_url, event.buy_tickets_link,
                      event.event_fee_currency, event.join_mode):
            if value is not None:
                assert len(value) <= 1024

    def test_a_timezone_that_is_not_text(self, models_post_new_branches_env):
        """A dict here is psycopg2's "can't adapt type", a different error from a string that is too long."""
        from app.models import Event

        post = new(models_post_new_branches_env, type='Event', startTime='2026-06-01T18:00:00Z',
                   timezone={'a': 1})
        assert Event.query.filter_by(post_id=post.id).one().timezone is None


class TestAVideoFromAPeer:
    """A video's thumbnail comes from the object's `icon`, which may be a list, an object or a bare string."""

    def test_a_video_with_an_icon(self, models_post_new_branches_env):
        from app.constants import POST_TYPE_VIDEO

        post = new(models_post_new_branches_env, type='Video', icon=[{'url': 'https://peer.test/thumb.png'}])
        assert post.type == POST_TYPE_VIDEO
        assert post.image.source_url == 'https://peer.test/thumb.png'

    def test_the_largest_icon_is_taken(self, models_post_new_branches_env):
        """The last entry, where the largest is conventionally offered."""
        post = new(models_post_new_branches_env, type='Video',
                   icon=[{'url': 'https://peer.test/small.png'},
                         {'url': 'https://peer.test/large.png'}])
        assert post.image.source_url == 'https://peer.test/large.png'

    @pytest.mark.parametrize('icon', [[], [5], [{}], [{'url': None}], [None],
                                      'https://peer.test/thumb.png', 5, None,
                                      {'url': 'https://peer.test/thumb.png'}])
    def test_an_icon_shape_that_used_to_lose_the_post(self, models_post_new_branches_env, icon):
        from app.constants import POST_TYPE_VIDEO

        post = new(models_post_new_branches_env, type='Video', icon=icon)
        assert post is not None
        assert post.type == POST_TYPE_VIDEO

    def test_a_video_with_no_icon_at_all(self, models_post_new_branches_env):
        from app.constants import POST_TYPE_VIDEO

        post = new(models_post_new_branches_env, type='Video')
        assert post.type == POST_TYPE_VIDEO
        assert post.image_id is None

    def test_the_url_is_the_objects_own_id(self, models_post_new_branches_env):
        post = new(models_post_new_branches_env, type='Video', icon=[])
        assert post.url == 'https://remote.test/p/' + post.ap_id.rsplit('/', 1)[1]


class TestAPostsLanguage:
    """A language that cannot be used costs the post its language, not the post."""

    @pytest.mark.parametrize('language', [
        {'identifier': 5, 'name': 'English'},
        {'identifier': 'e' * 50, 'name': 'English'},
        {'identifier': None, 'name': 'English'},
        {'identifier': 'en', 'name': 5},
        {},
        {'name': 'English'},
        'en',
        5,
        None,
        [],
    ])
    def test_the_post_arrives_whatever_the_language_is(self, models_post_new_branches_env, language):
        post = new(models_post_new_branches_env, language=language)

        assert post is not None
        assert post.title == 'a post'

    def test_a_usable_language_is_applied(self, models_post_new_branches_env):
        post = new(models_post_new_branches_env, language={'identifier': 'de', 'name': 'Deutsch'})

        assert post.language is not None
        assert post.language.code == 'de'

    def test_an_over_long_identifier_is_truncated_rather_than_dropped(self, models_post_new_branches_env):
        post = new(models_post_new_branches_env, language={'identifier': 'abcdefgh', 'name': 'x'})

        assert post.language.code == 'abcde'

    def test_a_language_with_no_name_takes_its_code(self, models_post_new_branches_env):
        post = new(models_post_new_branches_env, language={'identifier': 'nl'})

        assert post.language.code == 'nl'
        assert post.language.name == 'nl'
