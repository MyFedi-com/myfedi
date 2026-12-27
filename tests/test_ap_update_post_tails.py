"""What update_post_from_activity does after the shared head (title, language, tags, flair): the Video, Question and
Event blocks, then the links section that turns an attachment into the post's url, type, image and domain.
tests/test_ap_update_pair.py covers the head.

The function is called directly with a loaded Post and the Update's dict. It takes a Redis lock, which the shared
`redis_double` cannot serve (fakeredis without lupa has no Lua), so every test takes `redis_lock_only_double`.
autoflush is off, so a test expires the session before asserting: otherwise it would read values that were set but
never committed.

`http_mock` fails a test that registers a route nothing calls, so each test registers exactly the routes it reaches.
Celery is eager here, so `make_image_sizes` really fetches the image; the tests serve it a 404, which also proves that
the fetch was made. Every Update carries a `name`, because without one the head may write `post.url` from a link in
the body.
"""
import contextlib
from datetime import datetime
from unittest.mock import Mock

import httpx
import pytest
from sqlalchemy.exc import StatementError

from app import db
from app.activitypub.util import update_post_from_activity
from app.constants import (NOTIF_REPORT, POST_TYPE_ARTICLE, POST_TYPE_EVENT,
                           POST_TYPE_GALLERY, POST_TYPE_IMAGE, POST_TYPE_LINK, POST_TYPE_POLL,
                           POST_TYPE_VIDEO)
from app.models import (Event, File, Notification, PollChoice, PollChoiceVote,
                        Post, Role, User)
from app.utils import set_setting, utcnow
from tests.factories import (admin_role, make_community, make_community_member,
                             make_domain, make_instance, make_poll,
                             make_poll_choice, make_post, make_site, make_user)

PEER = 'peer.example'


class _RedisLockOnlyDouble:
    """`app.redis_client` stand-in whose `.lock(...)` is a context manager that does nothing."""

    def lock(self, *args, **kwargs):
        return contextlib.nullcontext()

    def set(self, *args, **kwargs):  # mark_site_active calls it: new content stamps the site's ETag clock
        return True

    def get(self, *args, **kwargs):
        return None


@pytest.fixture
def redis_lock_only_double(monkeypatch):
    monkeypatch.setattr('app.redis_client', _RedisLockOnlyDouble())


def _seed_post(software='lemmy'):
    """A local community owned by user 1, a remote author on PEER, and one Post. `software` is the post's instance
    software, which the flair branch reads.

    `make_community` hardcodes `instance_id=1` and `user_id=1`, so an instance and a user are seeded first to occupy
    those ids.
    """
    make_site()
    instance = make_instance(PEER, software=software)
    make_user(instance, 'community_owner')
    community = make_community(host=PEER)
    community.ap_fetched_at = utcnow()
    author = make_user(instance, 'author')
    post = make_post(community, author, ap_id=f'https://{PEER}/objects/1')
    db.session.commit()
    return post


def _update(**fields):
    """An Update activity with only the object fields a test names; the function reads nothing outside `object`."""
    return {'object': fields}


LIKES_URL = f'https://{PEER}/videos/1/likes'
DISLIKES_URL = f'https://{PEER}/videos/1/dislikes'


def _seed_vote_baseline(post):
    """Give every column the Video block writes a value it cannot produce, as the columns' defaults could pass for its
    output. `reply_count` is not zero, so that leaving it out of the ranking would show.
    """
    post.up_votes = 7
    post.down_votes = 5
    post.score = -3
    post.ranking = 99.5
    post.ranking_scaled = 88.0
    post.reply_count = 4
    db.session.commit()


class TestVideoVoteCollections:
    """The PeerTube block: it counts votes by fetching the `likes` and `dislikes` collections, then returns before the
    links section.
    """

    def test_both_vote_collections_are_counted(self, app, db_session, http_mock,
                                               redis_lock_only_double):
        """Upvotes start at 1 for the author's own, so 5 likes give 6."""
        post = _seed_post()
        _seed_vote_baseline(post)
        posted_at = post.posted_at
        http_mock.get(LIKES_URL).mock(return_value=httpx.Response(200, json={'totalItems': 5}))
        http_mock.get(DISLIKES_URL).mock(return_value=httpx.Response(200, json={'totalItems': 2}))

        update_post_from_activity(post, _update(type='Video', name='a post',
                                                likes=LIKES_URL, dislikes=DISLIKES_URL))

        # Read the committed row: without this the test would pass with the block's commit missing.
        db.session.expire(post)

        assert post.up_votes == 6
        assert post.down_votes == 2
        assert post.score == 4
        # score + reply_count, not score alone
        assert post.ranking == post.post_ranking(8, posted_at)
        # scale_by() is 4 for a community with at most one subscriber
        assert post.ranking_scaled == int(post.ranking + 4)

    def test_only_likes_present_counts_only_upvotes(self, app, db_session, http_mock,
                                                    redis_lock_only_double):
        post = _seed_post()
        _seed_vote_baseline(post)
        http_mock.get(LIKES_URL).mock(return_value=httpx.Response(200, json={'totalItems': 3}))

        update_post_from_activity(post, _update(type='Video', name='a post', likes=LIKES_URL))

        assert post.up_votes == 4
        assert post.down_votes == 0
        assert post.score == 4

    def test_neither_vote_collection_present_records_the_op_upvote(self, app, db_session,
                                                                   redis_lock_only_double):
        """The author's own upvote is still written."""
        post = _seed_post()
        _seed_vote_baseline(post)

        update_post_from_activity(post, _update(type='Video', name='a post'))

        assert post.up_votes == 1
        assert post.down_votes == 0
        assert post.score == 1

    def test_a_non_200_vote_collection_is_ignored(self, app, db_session, http_mock,
                                                  redis_lock_only_double):
        """The 404 carries valid JSON with a total, so only the status check can refuse it."""
        post = _seed_post()
        _seed_vote_baseline(post)
        http_mock.get(LIKES_URL).mock(return_value=httpx.Response(404, json={'totalItems': 99}))

        update_post_from_activity(post, _update(type='Video', name='a post', likes=LIKES_URL))

        assert post.up_votes == 1
        assert post.down_votes == 0
        assert post.score == 1

    def test_a_vote_collection_that_is_not_json_is_ignored(self, app, db_session, http_mock,
                                                           redis_lock_only_double):
        post = _seed_post()
        _seed_vote_baseline(post)
        http_mock.get(LIKES_URL).mock(return_value=httpx.Response(200, text='not json at all'))

        update_post_from_activity(post, _update(type='Video', name='a post', likes=LIKES_URL))

        assert post.up_votes == 1
        assert post.down_votes == 0
        assert post.score == 1

    def test_a_vote_collection_without_total_items_is_ignored(self, app, db_session, http_mock,
                                                              redis_lock_only_double):
        """The body is not empty: `{}` would be refused as falsy, whatever its keys."""
        post = _seed_post()
        _seed_vote_baseline(post)
        http_mock.get(LIKES_URL).mock(
            return_value=httpx.Response(200, json={'type': 'OrderedCollection'}))

        update_post_from_activity(post, _update(type='Video', name='a post', likes=LIKES_URL))

        assert post.up_votes == 1
        assert post.down_votes == 0
        assert post.score == 1

    def test_the_video_block_returns_before_the_links_section(self, app, db_session,
                                                              redis_lock_only_double):
        """If it went on, the links section would find no attachment, clear the url and make the post an article."""
        post = _seed_post()
        post.url = f'https://{PEER}/w/abc123'
        post.type = POST_TYPE_VIDEO
        db.session.commit()

        update_post_from_activity(post, _update(type='Video', name='a post'))

        assert post.url == f'https://{PEER}/w/abc123'
        assert post.type == POST_TYPE_VIDEO
        # the block did run
        assert post.up_votes == 1


class TestVideoVoteCollectionRetry:
    """Inbox processing never sleeps and asks again: a failed fetch leaves that collection uncounted."""

    def test_a_failed_fetch_is_not_retried(self, app, db_session, http_mock, redis_lock_only_double,
                                           monkeypatch):
        slept = Mock()
        monkeypatch.setattr('app.activitypub.util.time.sleep', slept)
        monkeypatch.setattr('app.utils.sleep', slept)
        post = _seed_post()
        _seed_vote_baseline(post)
        route = http_mock.get(LIKES_URL).mock(side_effect=[
            httpx.ConnectError('boom'),
            httpx.Response(200, json={'totalItems': 9}),
        ])

        update_post_from_activity(post, _update(type='Video', name='a post', likes=LIKES_URL))

        assert route.call_count == 1
        slept.assert_not_called()
        assert post.up_votes == 1
        assert post.down_votes == 0
        assert post.score == 1


END_TIME = '2027-01-01T12:00:00+00:00'

# END_TIME as stored: naive UTC. END_TIME_OTHER_OFFSET is the same wall-clock time five hours ahead of UTC, so another
# instant; END_TIME alone could not tell "offset dropped" from "converted to UTC".
END_TIME_STORED = datetime(2027, 1, 1, 12, 0)
END_TIME_OTHER_OFFSET = '2027-01-01T12:00:00+05:00'
END_TIME_OTHER_OFFSET_STORED = datetime(2027, 1, 1, 7, 0)

SEEDED_END_TIME = datetime(2020, 6, 1, 9, 30)


def _poll_update(*choices, end_time=None, mode_key='oneOf'):
    """A `Question` Update with `choices` as its vote list, each passed on exactly as given, so a test can send a
    malformed one. `mode_key` is `oneOf` (one answer) or `anyOf` (several).
    """
    obj = {'type': 'Question', 'name': 'a poll', mode_key: list(choices)}
    if end_time is not None:
        obj['endTime'] = end_time
    return {'object': obj}


def _choice(name, total=None):
    """One entry in a Question's vote list. Without a `total` it has no `replies`, as from a peer that sends no
    counts.
    """
    vote = {'name': name}
    if total is not None:
        vote['replies'] = {'totalItems': total}
    return vote


def _seed_poll(post, choices, mode='single'):
    """A `Poll` on `post` plus one `PollChoice` per `(choice_text, num_votes)`. Pass a non-zero `num_votes`: 0 is the
    column's default, so it would not show whether anything was written.
    """
    poll = make_poll(post, mode=mode)
    rows = []
    for i, (choice_text, num_votes) in enumerate(choices, start=1):
        row = make_poll_choice(post, choice_text, sort_order=i)
        row.num_votes = num_votes
        rows.append(row)
    db.session.commit()
    return poll, rows


def _seed_link_witness(post):
    """Seed `post.url` and `post.type` with values the links section would overwrite. A test that expects the poll
    rows unchanged asserts the url too, to show that the Question block ran and returned.
    """
    post.url = f'https://{PEER}/post/1'
    post.type = POST_TYPE_POLL
    db.session.commit()


def _stored_choices(post):
    """`(choice_text, num_votes)` for `post`'s choices in `sort_order`, queried afresh, so a row that was deleted and
    created again is seen as the new one.
    """
    rows = PollChoice.query.filter_by(post_id=post.id).order_by(PollChoice.sort_order).all()
    return [(row.choice_text, row.num_votes) for row in rows]


def _stored_sort_orders(post):
    """`(choice_text, sort_order)` for `post`'s choices in insertion order. Ordering by `sort_order` would hide a
    wrong numbering.
    """
    rows = PollChoice.query.filter_by(post_id=post.id).order_by(PollChoice.id).all()
    return [(row.choice_text, row.sort_order) for row in rows]


def _seed_choice_vote(post, choice):
    """One `PollChoiceVote` on `choice`. It needs `post_id`, the only column the DELETE matches on."""
    voter = make_user(post.instance, 'voter')
    vote = PollChoiceVote(choice_id=choice.id, user_id=voter.id, post_id=post.id)
    db.session.add(vote)
    db.session.commit()
    return vote


class TestQuestionRouting:
    """Which key supplies the vote list, and the poll mode it means. The mode is stored only by an edit, so these
    tests send zero totals and an `endTime`.
    """

    def test_one_of_supplies_the_vote_list_and_records_mode_single(self, app, db_session,
                                                                   redis_lock_only_double):
        """The poll is seeded with the other mode, and the choice with a name the Update does not use."""
        post = _seed_post()
        poll, _ = _seed_poll(post, [('Red', 7)], mode='multiple')

        update_post_from_activity(post, _poll_update(_choice('Yes', 0), _choice('No', 0),
                                                     end_time=END_TIME))

        db.session.expire_all()

        assert poll.mode == 'single'
        assert _stored_choices(post) == [('Yes', 0), ('No', 0)]

    def test_any_of_supplies_the_vote_list_and_records_mode_multiple(self, app, db_session,
                                                                     redis_lock_only_double):
        post = _seed_post()
        poll, _ = _seed_poll(post, [('Red', 7)], mode='single')

        update_post_from_activity(post, _poll_update(_choice('Yes', 0), _choice('No', 0),
                                                     end_time=END_TIME, mode_key='anyOf'))

        db.session.expire_all()

        assert poll.mode == 'multiple'
        assert _stored_choices(post) == [('Yes', 0), ('No', 0)]

    def test_neither_one_of_nor_any_of_writes_nothing(self, app, db_session,
                                                      redis_lock_only_double):
        post = _seed_post()
        _seed_link_witness(post)
        poll, _ = _seed_poll(post, [('Red', 7)], mode='multiple')

        update_post_from_activity(post, _update(type='Question', name='a poll'))

        db.session.expire_all()

        assert poll.mode == 'multiple'
        assert poll.end_poll is None
        assert _stored_choices(post) == [('Red', 7)]
        # the block was entered and returned
        assert post.url == f'https://{PEER}/post/1'


class TestQuestionVoteCountGuards:
    """Votes without a `name`, `replies` or `totalItems` are left out of the sum that tells an edit (0) from a totals
    update.

    Skipping is visible only through that choice. No Update here has an `endTime`, so an edit writes nothing, while
    the totals path would overwrite the seeded counts.
    """

    def test_a_vote_with_no_name_is_not_counted(self, app, db_session,
                                                redis_lock_only_double):
        """The nameless vote is the one with a total."""
        post = _seed_post()
        _seed_link_witness(post)
        _seed_poll(post, [('Yes', 7)])

        update_post_from_activity(post, _poll_update({'replies': {'totalItems': 5}},
                                                     _choice('Yes', 0)))

        db.session.expire_all()
        assert _stored_choices(post) == [('Yes', 7)]
        assert post.url == f'https://{PEER}/post/1'

    def test_a_vote_with_no_replies_is_not_counted(self, app, db_session,
                                                   redis_lock_only_double):
        post = _seed_post()
        _seed_link_witness(post)
        _seed_poll(post, [('Yes', 7), ('No', 11)])

        update_post_from_activity(post, _poll_update(_choice('Yes'), _choice('No', 0)))

        db.session.expire_all()
        assert _stored_choices(post) == [('Yes', 7), ('No', 11)]
        assert post.url == f'https://{PEER}/post/1'

    def test_replies_without_total_items_is_not_counted(self, app, db_session,
                                                        redis_lock_only_double):
        """`replies` is not empty, so checking only that it is truthy would not do."""
        post = _seed_post()
        _seed_link_witness(post)
        _seed_poll(post, [('Yes', 7), ('No', 11)])

        update_post_from_activity(post, _poll_update(
            {'name': 'Yes', 'replies': {'type': 'Collection'}}, _choice('No', 0)))

        db.session.expire_all()
        assert _stored_choices(post) == [('Yes', 7), ('No', 11)]
        assert post.url == f'https://{PEER}/post/1'


class TestQuestionEditPath:
    """An Update whose usable totals add up to 0 is an edit of the poll: with a Poll row and a readable `endTime` it
    stores the end time and mode, and replaces the whole set of choices.

    The sum is also 0 when votes were skipped or the list is empty. The loop that creates the new choices skips only a
    vote with no `name`, as it reads nothing else.
    """

    def test_the_seeded_choices_and_their_votes_are_deleted_and_replaced(
            self, app, db_session, redis_lock_only_double):
        """The old choices have names the Update does not use, so their absence shows the delete. The ids show that
        the new rows were not made by renaming the old ones.
        """
        post = _seed_post()
        _, rows = _seed_poll(post, [('Old A', 7), ('Old B', 11)])
        _seed_choice_vote(post, rows[0])
        seeded_ids = {row.id for row in rows}
        assert len(seeded_ids) == 2

        update_post_from_activity(post, _poll_update(_choice('Yes', 0), _choice('No', 0),
                                                     end_time=END_TIME))

        db.session.expire_all()

        assert _stored_choices(post) == [('Yes', 0), ('No', 0)]
        assert PollChoiceVote.query.count() == 0
        recreated_ids = {row.id for row in PollChoice.query.filter_by(post_id=post.id).all()}
        assert len(recreated_ids) == 2
        assert seeded_ids.isdisjoint(recreated_ids)

    def test_an_empty_vote_list_deletes_every_choice_and_recreates_none(
            self, app, db_session, redis_lock_only_double):
        """With nothing created again, an empty table can only be the delete. `end_poll` shows that the edit ran."""
        post = _seed_post()
        poll, rows = _seed_poll(post, [('Old A', 7), ('Old B', 11)])
        poll.end_poll = SEEDED_END_TIME
        db.session.commit()
        _seed_choice_vote(post, rows[1])

        update_post_from_activity(post, _poll_update(end_time=END_TIME))

        db.session.expire_all()

        assert _stored_choices(post) == []
        assert PollChoiceVote.query.count() == 0
        assert poll.end_poll == END_TIME_STORED

    def test_a_post_with_no_poll_row_writes_nothing(self, app, db_session,
                                                    redis_lock_only_double):
        """A choice belongs to the post, not to the poll, so choices can exist without a Poll row and would show a
        delete.
        """
        post = _seed_post()
        _seed_link_witness(post)
        make_poll_choice(post, 'Old A', sort_order=1).num_votes = 7
        make_poll_choice(post, 'Old B', sort_order=2).num_votes = 11
        db.session.commit()

        update_post_from_activity(post, _poll_update(_choice('Yes', 0), _choice('No', 0),
                                                     end_time=END_TIME))

        db.session.expire_all()

        assert _stored_choices(post) == [('Old A', 7), ('Old B', 11)]
        assert post.url == f'https://{PEER}/post/1'

    def test_an_update_with_no_end_time_returns_before_the_writes(
            self, app, db_session, redis_lock_only_double):
        """Neither the mode, the end time, the choices nor the vote may change."""
        post = _seed_post()
        _seed_link_witness(post)
        poll, rows = _seed_poll(post, [('Old A', 7), ('Old B', 11)], mode='multiple')
        poll.end_poll = SEEDED_END_TIME
        db.session.commit()
        _seed_choice_vote(post, rows[0])

        update_post_from_activity(post, _poll_update(_choice('Yes', 0), _choice('No', 0)))

        db.session.expire_all()

        assert poll.mode == 'multiple'
        assert poll.end_poll == SEEDED_END_TIME
        assert _stored_choices(post) == [('Old A', 7), ('Old B', 11)]
        assert PollChoiceVote.query.count() == 1
        assert post.url == f'https://{PEER}/post/1'

    def test_the_end_time_string_is_cast_by_postgres_to_a_naive_datetime(
            self, app, db_session, redis_lock_only_double):
        """The deadline is stored as naive UTC, whatever offset the peer used. The second Update names the same
        wall-clock time at another offset, so it must store another value.
        """
        post = _seed_post()
        poll, _ = _seed_poll(post, [('Old A', 7)])
        poll.end_poll = SEEDED_END_TIME
        db.session.commit()

        update_post_from_activity(post, _poll_update(_choice('Yes', 0), end_time=END_TIME))

        db.session.expire_all()

        assert poll.end_poll == END_TIME_STORED
        assert poll.end_poll.tzinfo is None

        poll.end_poll = SEEDED_END_TIME
        db.session.commit()

        update_post_from_activity(post, _poll_update(_choice('Yes', 0),
                                                     end_time=END_TIME_OTHER_OFFSET))

        db.session.expire_all()

        assert poll.end_poll == END_TIME_OTHER_OFFSET_STORED
        assert poll.end_poll != END_TIME_STORED

    def test_an_end_time_that_is_not_a_date_leaves_the_poll_alone(
            self, app, db_session, redis_lock_only_double):
        """Assigning such a string to the column would fail at commit and lose the whole edit."""
        post = _seed_post()
        poll, _ = _seed_poll(post, [('Old A', 7)])
        poll.end_poll = SEEDED_END_TIME
        db.session.commit()

        update_post_from_activity(post, _poll_update(_choice('Yes', 0),
                                                     end_time='not a date'))

        db.session.expire_all()

        assert poll.end_poll == SEEDED_END_TIME
        assert [choice.choice_text for choice
                in PollChoice.query.filter_by(post_id=post.id)] == ['Old A']

    @pytest.mark.parametrize('end_time', [5, [], {}, '', '2027-13-45T99:99:99Z'])
    def test_other_end_times_it_will_not_read(self, app, db_session,
                                              redis_lock_only_double, end_time):
        post = _seed_post()
        poll, _ = _seed_poll(post, [('Old A', 7)])
        poll.end_poll = SEEDED_END_TIME
        db.session.commit()

        update_post_from_activity(post, _poll_update(_choice('Yes', 0),
                                                     end_time=end_time))

        db.session.expire_all()
        assert poll.end_poll == SEEDED_END_TIME

    def test_choices_are_numbered_from_one_in_the_order_the_update_lists_them(
            self, app, db_session, redis_lock_only_double):
        post = _seed_post()
        _seed_poll(post, [('Old', 7)])

        update_post_from_activity(post, _poll_update(_choice('Yes', 0), _choice('No', 0),
                                                     _choice('Maybe', 0), end_time=END_TIME))

        db.session.expire_all()

        assert _stored_sort_orders(post) == [('Yes', 1), ('No', 2), ('Maybe', 3)]

    def test_a_nameless_vote_is_skipped_and_the_rest_stay_contiguous(
            self, app, db_session, redis_lock_only_double):
        """The nameless vote must not use up a number. Its total is 0 so that it cannot turn the Update into a totals
        update.
        """
        post = _seed_post()
        _seed_poll(post, [('Old', 7)])

        update_post_from_activity(post, _poll_update(_choice('Yes', 0),
                                                     {'replies': {'totalItems': 0}},
                                                     _choice('No', 0), end_time=END_TIME))

        db.session.expire_all()

        assert _stored_sort_orders(post) == [('Yes', 1), ('No', 2)]

    def test_votes_with_names_but_no_replies_are_still_recreated(
            self, app, db_session, redis_lock_only_double):
        """A vote with a name and no `replies` is enough to create the choice. Skipping it here, as the counting loop
        does, would empty the poll.
        """
        post = _seed_post()
        _seed_poll(post, [('Old', 7)])

        update_post_from_activity(post, _poll_update(_choice('Yes'), _choice('No'),
                                                     end_time=END_TIME))

        db.session.expire_all()

        assert _stored_sort_orders(post) == [('Yes', 1), ('No', 2)]

    def test_cancelling_totals_do_not_take_the_edit_path(self, app, db_session,
                                                          redis_lock_only_double):
        """A negative total is no count. Added up, -3 and 3 would be 0, which means an edit and would delete every
        choice and vote.
        """
        post = _seed_post()
        _seed_poll(post, [('Yes', 7), ('No', 11)])

        update_post_from_activity(post, _poll_update(_choice('Yes', -3), _choice('No', 3),
                                                     end_time=END_TIME))

        db.session.expire_all()

        assert _stored_choices(post) == [('Yes', 7), ('No', 3)]


class TestQuestionTotalsUpdate:
    """With a non-zero sum, each vote's total is written to the choice of that name, in place. Every seeded count
    differs from the total sent for it.
    """

    def test_a_matching_choice_takes_the_new_total(self, app, db_session,
                                                   redis_lock_only_double):
        post = _seed_post()
        _, (yes,) = _seed_poll(post, [('Yes', 7)])

        update_post_from_activity(post, _poll_update(_choice('Yes', 3)))

        db.session.expire_all()

        assert yes.num_votes == 3
        assert _stored_choices(post) == [('Yes', 3)]

    def test_a_vote_naming_an_unknown_choice_is_ignored(self, app, db_session,
                                                        redis_lock_only_double):
        """The 'Yes' vote still lands, so the loop did not give up."""
        post = _seed_post()
        _seed_poll(post, [('Yes', 7)])

        update_post_from_activity(post, _poll_update(_choice('Yes', 3), _choice('Maybe', 9)))

        db.session.expire_all()

        assert _stored_choices(post) == [('Yes', 3)]

    def test_two_choices_are_updated_in_one_update(self, app, db_session,
                                                   redis_lock_only_double):
        post = _seed_post()
        _seed_poll(post, [('Yes', 7), ('No', 11)])

        update_post_from_activity(post, _poll_update(_choice('Yes', 3), _choice('No', 5)))

        db.session.expire_all()

        assert _stored_choices(post) == [('Yes', 3), ('No', 5)]

    def test_the_totals_path_returns_before_the_links_section(self, app, db_session,
                                                              redis_lock_only_double):
        post = _seed_post()
        _seed_link_witness(post)
        _seed_poll(post, [('Yes', 7)])

        update_post_from_activity(post, _poll_update(_choice('Yes', 3)))

        db.session.expire_all()

        assert post.url == f'https://{PEER}/post/1'
        assert post.type == POST_TYPE_POLL
        # the block did run
        assert _stored_choices(post) == [('Yes', 3)]

    def test_a_total_that_is_not_a_non_negative_int_is_ignored(self, app, db_session,
                                                               redis_lock_only_double):
        """Each of these is treated like a missing total, and the well-formed vote after them still lands."""
        post = _seed_post()
        _seed_poll(post, [('A', 7), ('B', 11), ('C', 13), ('D', 17), ('E', 19), ('F', 23)])

        update_post_from_activity(post, _poll_update(
            _choice('A', '3'), {'name': 'B', 'replies': {'totalItems': None}}, _choice('C', 3.5), _choice('D', -2),
            _choice('E', True), _choice('F', 5)))

        db.session.expire_all()

        assert _stored_choices(post) == [('A', 7), ('B', 11), ('C', 13), ('D', 17), ('E', 19), ('F', 5)]

    def test_malformed_votes_are_skipped_and_their_siblings_still_land(
            self, app, db_session, redis_lock_only_double):
        """One vote for each missing key, between two good ones. 'Maybe' names a real choice, because its missing
        total is read only once a choice was found.
        """
        post = _seed_post()
        _seed_poll(post, [('Yes', 7), ('No', 11), ('Maybe', 13), ('Later', 17)])

        update_post_from_activity(post, _poll_update(
            _choice('Yes', 3),
            {'replies': {'totalItems': 0}},
            _choice('No'),
            {'name': 'Maybe', 'replies': {'type': 'Collection'}},
            _choice('Later', 5)))

        db.session.expire_all()

        assert _stored_choices(post) == [('Yes', 3), ('No', 11), ('Maybe', 13), ('Later', 5)]


# The scheduling fields the Event block reads. Each value differs from what `_seed_event_post` stores.
EVENT_FIELDS = {
    'startTime': '2031-03-04T18:30:00',
    'endTime': '2031-03-04T21:45:00',
    'timezone': 'Europe/Berlin',
    'maximumAttendeeCapacity': 250,
    'participantCount': 42,
    'onlineLink': f'https://{PEER}/events/1/stream',
    'joinMode': 'external',
    'externalParticipationUrl': f'https://{PEER}/events/1/rsvp',
    'anonymousParticipation': True,
    'isOnline': True,
    'buyTicketsLink': f'https://{PEER}/events/1/tickets',
    'feeCurrency': 'EUR',
    'feeAmount': 12.5,
}

EVENT_START = datetime(2031, 3, 4, 18, 30)
EVENT_END = datetime(2031, 3, 4, 21, 45)

OLD_BANNER = f'https://{PEER}/banners/old.png'
NEW_BANNER = f'https://{PEER}/banners/new.png'


def _seed_event_post():
    """An Event-typed `Post` with an `Event` row, returned as `(post, event)`.

    Each column has a value that is neither what the Update sends nor the column's default. The two booleans are
    False, their default, because the Update sets them to True. `post.url` is None, so an Update without an attachment
    changes no url and reaches only the Event block.
    """
    post = _seed_post()
    post.type = POST_TYPE_EVENT
    post.url = None
    event = Event(post_id=post.id,
                  start=datetime(2020, 1, 2, 9, 0),
                  end=datetime(2020, 1, 2, 10, 0),
                  timezone='UTC',
                  max_attendees=5,
                  participant_count=3,
                  online_link=f'https://{PEER}/events/0/stream',
                  join_mode='restricted',
                  external_participation_url=f'https://{PEER}/events/0/rsvp',
                  anonymous_participation=False,
                  online=False,
                  buy_tickets_link=f'https://{PEER}/events/0/tickets',
                  event_fee_currency='USD',
                  event_fee_amount=3.0)
    db.session.add(event)
    db.session.commit()
    return post, event


def _event_update(**overrides):
    """An `Event` object with every key of EVENT_FIELDS, plus anything in `overrides`, such as `image`."""
    fields = {'type': 'Event', 'name': 'an event'}
    fields.update(EVENT_FIELDS)
    fields.update(overrides)
    return _update(**fields)


def _attach_banner(post, source_url):
    """Give `post` an existing banner and return the `File` row's id. The caller chooses the `source_url`, to tell the
    old banner from the new one: ids restart at 1 in every test.
    """
    banner = File(source_url=source_url)
    db.session.add(banner)
    db.session.commit()
    post.image_id = banner.id
    db.session.commit()
    return banner.id


def _stored_event(post):
    db.session.expire_all()
    return Event.query.filter_by(post_id=post.id).one()


class TestEventBlock:
    """The Event block copies the scheduling fields to the `Event` row and replaces the banner, then goes on to the
    links section.

    Resizing a banner leaves nothing in the database, so where one is fetched the registered 404 is what proves it.
    """

    def test_every_event_field_takes_the_update_s_value(self, app, db_session,
                                                        redis_lock_only_double):
        post, _ = _seed_event_post()

        update_post_from_activity(post, _event_update())

        event = _stored_event(post)
        assert event.start == EVENT_START
        assert event.end == EVENT_END
        assert event.timezone == 'Europe/Berlin'
        assert event.max_attendees == 250
        assert event.participant_count == 42
        assert event.online_link == f'https://{PEER}/events/1/stream'
        assert event.join_mode == 'external'
        assert event.external_participation_url == f'https://{PEER}/events/1/rsvp'
        assert event.anonymous_participation is True
        assert event.online is True
        assert event.buy_tickets_link == f'https://{PEER}/events/1/tickets'
        assert event.event_fee_currency == 'EUR'
        assert event.event_fee_amount == 12.5

    def test_an_update_carrying_an_image_replaces_the_banner(self, app, db_session,
                                                             http_mock,
                                                             redis_lock_only_double):
        post, _ = _seed_event_post()
        old_id = _attach_banner(post, OLD_BANNER)
        http_mock.get(NEW_BANNER).respond(404)

        update_post_from_activity(post, _event_update(image={'url': NEW_BANNER}))

        db.session.expire_all()
        new_id = post.image_id
        assert new_id is not None
        assert len({old_id, new_id}) == 2
        assert db.session.get(File, new_id).source_url == NEW_BANNER
        assert File.query.filter_by(id=old_id).count() == 0
        assert File.query.count() == 1

    def test_an_update_with_no_image_clears_the_banner(self, app, db_session,
                                                       redis_lock_only_double):
        post, _ = _seed_event_post()
        old_id = _attach_banner(post, OLD_BANNER)

        update_post_from_activity(post, _event_update())

        db.session.expire_all()
        assert post.image_id is None
        assert File.query.filter_by(id=old_id).count() == 0
        assert File.query.count() == 0

    def test_an_image_with_no_url_is_treated_as_no_image_at_all(
            self, app, db_session, redis_lock_only_double):
        """ActivityPub allows an `image` without a url, for a banner the peer has removed. The rest of the Update
        still applies.
        """
        post, _ = _seed_event_post()
        old_id = _attach_banner(post, OLD_BANNER)

        update_post_from_activity(post, _event_update(image={'type': 'Image'}))

        db.session.expire_all()
        assert post.image_id is None
        assert File.query.filter_by(id=old_id).count() == 0
        assert File.query.count() == 0
        assert _stored_event(post).timezone == 'Europe/Berlin'

    def test_the_banner_is_stored_when_remote_image_caching_is_off(
            self, app, db_session, redis_lock_only_double):
        """It does not prove that nothing is fetched: `make_image_sizes` swallows a failed request, the test harness's
        own block included.
        """
        set_setting('cache_remote_images_locally', False)
        post, _ = _seed_event_post()

        update_post_from_activity(post, _event_update(image={'url': NEW_BANNER}))

        db.session.expire_all()
        assert post.image_id is not None
        assert db.session.get(File, post.image_id).source_url == NEW_BANNER

    def test_a_post_with_no_event_row_is_left_alone(self, app, db_session,
                                                    redis_lock_only_double):
        """The Update has an image, so a block that ran would have replaced the banner."""
        post = _seed_post()
        post.type = POST_TYPE_EVENT
        post.url = None
        old_id = _attach_banner(post, OLD_BANNER)

        update_post_from_activity(post, _event_update(image={'url': NEW_BANNER}))

        db.session.expire_all()
        assert Event.query.count() == 0
        assert post.image_id == old_id
        assert File.query.count() == 1
        assert db.session.get(File, old_id).source_url == OLD_BANNER

    def test_an_update_whose_type_is_not_event_leaves_the_event_row_alone(
            self, app, db_session, redis_lock_only_double):
        post, _ = _seed_event_post()

        update_post_from_activity(post, _update(type='Page', name='an event'))

        event = _stored_event(post)
        assert event.start == datetime(2020, 1, 2, 9, 0)
        assert event.timezone == 'UTC'
        assert event.max_attendees == 5
        assert event.join_mode == 'restricted'
        assert event.event_fee_currency == 'USD'


# Urls the walk is asked to take, one per kind of attachment
LINK_HREF_URL = f'https://{PEER}/attachments/link-href'
LINK_URL_URL = f'https://{PEER}/attachments/link-url'
DOCUMENT_URL = f'https://{PEER}/attachments/document'
AUDIO_URL = f'https://{PEER}/attachments/audio'
IMAGE_URL = f'https://{PEER}/attachments/image'

# A url the walk must not take. It has no route, so reaching it also fails on the request.
UNTAKEN_URL = f'https://{PEER}/attachments/never-taken'

# The url before the Update. It is on PEER like the others: a change of domain would run the checks for suspicious
# domains.
SEEDED_URL = f'https://{PEER}/attachments/seeded'

UPDATE_NAME = 'the updated title'
AUDIO_NAME = 'the podcast episode'


def _seed_link_post():
    """A link post with a url. The type is neither what the Updates produce nor the column's default, and not an
    event, whose url would be kept.
    """
    post = _seed_post()
    post.type = POST_TYPE_LINK
    post.url = SEEDED_URL
    db.session.commit()
    return post


def _attachment_update(*attachment):
    """An Update whose `object` carries `attachment` as a list. Its type 'Page' is Lemmy's, and keeps the blocks for
    videos, polls and events out of the way.
    """
    return _update(type='Page', name=UPDATE_NAME, attachment=list(attachment))


def _taken(http_mock, url):
    """Register the two requests made for a url that is taken: a HEAD that calls it an image, so the post becomes an
    image post, and the GET for its thumbnail, answered 404.
    """
    http_mock.head(url).respond(200, headers={'Content-Type': 'image/jpeg'})
    http_mock.get(url).respond(404)


class TestAttachmentDispatchGuard:
    """What is not walked leaves the post with no url, which makes it an article."""

    def test_an_empty_attachment_list_is_not_walked(self, app, db_session,
                                                    redis_lock_only_double):
        post = _seed_link_post()

        update_post_from_activity(post, _attachment_update())

        db.session.expire_all()
        assert post.url is None
        assert post.type == POST_TYPE_ARTICLE

    def test_an_attachment_whose_first_entry_has_no_type_is_not_walked(
            self, app, db_session, redis_lock_only_double):
        post = _seed_link_post()

        update_post_from_activity(post, _attachment_update({'url': UNTAKEN_URL}))

        db.session.expire_all()
        assert post.url is None
        assert post.type == POST_TYPE_ARTICLE


class TestAttachmentDispatchArms:
    """Which attachment supplies the url. In a list, an entry before the right one has no usable url, and an entry
    after it must never be reached.
    """

    def test_a_link_attachment_takes_href_and_stops_the_walk(
            self, app, db_session, http_mock, redis_lock_only_double):
        """The first `Link` has neither `href` nor `url`. `href` is what Lemmy before 0.19.4 sends."""
        post = _seed_link_post()
        _taken(http_mock, LINK_HREF_URL)

        update_post_from_activity(post, _attachment_update(
            {'type': 'Link'},
            {'type': 'Link', 'href': LINK_HREF_URL},
            {'type': 'Document', 'url': UNTAKEN_URL}))

        db.session.expire_all()
        assert post.url == LINK_HREF_URL
        assert post.type == POST_TYPE_IMAGE

    def test_a_link_attachment_with_no_href_falls_back_to_url(
            self, app, db_session, http_mock, redis_lock_only_double):
        """NodeBB sends `url`."""
        post = _seed_link_post()
        _taken(http_mock, LINK_URL_URL)

        update_post_from_activity(post, _attachment_update(
            {'type': 'Link', 'url': LINK_URL_URL}))

        db.session.expire_all()
        assert post.url == LINK_URL_URL
        assert post.type == POST_TYPE_IMAGE

    def test_a_document_attachment_supplies_the_url_and_stops_the_walk(
            self, app, db_session, http_mock, redis_lock_only_double):
        """Mastodon sends a `Document`."""
        post = _seed_link_post()
        _taken(http_mock, DOCUMENT_URL)

        update_post_from_activity(post, _attachment_update(
            {'type': 'Document', 'url': ''},
            {'type': 'Document', 'url': DOCUMENT_URL},
            {'type': 'Link', 'href': UNTAKEN_URL}))

        db.session.expire_all()
        assert post.url == DOCUMENT_URL
        assert post.type == POST_TYPE_IMAGE

    def test_an_audio_attachment_supplies_the_url_and_its_name_becomes_the_title(
            self, app, db_session, http_mock, redis_lock_only_double):
        """WordPress podcasts send an `Audio`. The title asserted is neither the seeded one nor the Update's own name.
        """
        post = _seed_link_post()
        _taken(http_mock, AUDIO_URL)

        update_post_from_activity(post, _attachment_update(
            {'type': 'Audio', 'url': ''},
            {'type': 'Audio', 'url': AUDIO_URL, 'name': AUDIO_NAME},
            {'type': 'Link', 'href': UNTAKEN_URL}))

        db.session.expire_all()
        assert post.url == AUDIO_URL
        assert post.title == AUDIO_NAME
        assert post.type == POST_TYPE_IMAGE

    def test_an_audio_attachment_with_no_name_leaves_the_title_alone(
            self, app, db_session, http_mock, redis_lock_only_double):
        """The title is the Update's own name, so the head did run."""
        post = _seed_link_post()
        _taken(http_mock, AUDIO_URL)

        update_post_from_activity(post, _attachment_update(
            {'type': 'Audio', 'url': AUDIO_URL}))

        db.session.expire_all()
        assert post.url == AUDIO_URL
        assert post.title == UPDATE_NAME

    def test_an_image_only_attachment_list_reaches_the_second_pass(
            self, app, db_session, http_mock, redis_lock_only_double):
        """PixelFed, PieFed and Lemmy since 0.19.4 send an `Image`, which only a second pass over the list looks at.
        The `Link` has no url and must not be taken for an image.
        """
        post = _seed_link_post()
        _taken(http_mock, IMAGE_URL)

        update_post_from_activity(post, _attachment_update(
            {'type': 'Link'},
            {'type': 'Image', 'url': IMAGE_URL}))

        db.session.expire_all()
        assert post.url == IMAGE_URL
        assert post.type == POST_TYPE_IMAGE

    def test_a_list_with_both_an_image_and_a_link_takes_the_link(
            self, app, db_session, http_mock, redis_lock_only_double):
        """Mbin sends link posts with both, and the image is only the preview."""
        post = _seed_link_post()
        _taken(http_mock, LINK_HREF_URL)

        update_post_from_activity(post, _attachment_update(
            {'type': 'Image', 'url': IMAGE_URL},
            {'type': 'Link', 'href': LINK_HREF_URL}))

        db.session.expire_all()
        assert post.url == LINK_HREF_URL
        assert File.query.filter_by(source_url=IMAGE_URL).count() == 0
        assert db.session.get(File, post.image_id).source_url == LINK_HREF_URL


class TestAttachmentDispatchIsNotFedNonLists:
    """A single attachment as a dict, not a list."""

    def test_a_dict_attachment_is_not_walked_as_a_list(self, app, db_session,
                                                       http_mock,
                                                       redis_lock_only_double):
        """Mastodon and a.gup.pe send this."""
        post = _seed_link_post()
        _taken(http_mock, DOCUMENT_URL)

        update_post_from_activity(post, _update(
            type='Page', name=UPDATE_NAME,
            attachment={'type': 'Document', 'url': DOCUMENT_URL}))

        db.session.expire_all()
        assert post.url == DOCUMENT_URL
        assert post.type == POST_TYPE_IMAGE


# Urls the links section sorts into types, all on PEER so that the domain does not change
CHANGED_IMAGE_URL = f'https://{PEER}/changed/photo'
CHANGED_LINK_URL = f'https://{PEER}/changed/article'

# A video hosting site (the PeerTube rule 'videos/watch') whose path has no video extension
CHANGED_VIDEO_SITE_URL = f'https://{PEER}/videos/watch/9f2'

# A video file by its extension, on no known hosting site
CHANGED_VIDEO_FILE_URL = f'https://{PEER}/changed/clip.mp4'

# One url for each place the thumbnail can come from
OBJECT_IMAGE_URL = f'https://{PEER}/changed/from-object-image.png'
OG_IMAGE_URL = f'https://{PEER}/changed/from-og-image.png'
OG_IMAGE_URL_TAG_URL = f'https://{PEER}/changed/from-og-image-url.png'

OG_RELATIVE_IMAGE = '/changed/relative.png'

OG_TITLE = 'the page the peer linked to'

ATTACHMENT_ALT = 'a caption the peer supplied'
UNTAKEN_ALT = 'the caption on the entry the url came from'

# `fixup_url` turns a youtube link into a thumbnail url and an embed url that both differ from it, so these show which
# of the three the code used. The time in the link becomes `start` in the embed url.
YOUTUBE_WATCH_URL = 'https://www.youtube.com/watch?v=abc123&t=90'
YOUTUBE_THUMBNAIL_URL = 'https://youtu.be/abc123'
YOUTUBE_EMBED_URL = 'https://www.youtube.com/watch?v=abc123&start=90'

# The same for an image url: the path is not '/watch', so the file name is taken as the video id
YOUTUBE_IMAGE_URL = 'https://www.youtube.com/photo.png'
YOUTUBE_IMAGE_EMBED_URL = 'https://www.youtube.com/watch?v=photo.png'

# The image a post has before the Update
EXISTING_IMAGE = f'https://{PEER}/changed/already-here.png'


def _seed_image_typed_post():
    """`_seed_link_post`'s post as an image post, for the tests that expect POST_TYPE_LINK."""
    post = _seed_link_post()
    post.type = POST_TYPE_IMAGE
    db.session.commit()
    return post


def _linked_update(url, **extra):
    """An Update with a single `Link` to `url`. `extra` adds other fields, such as `image`."""
    fields = {'type': 'Page', 'name': UPDATE_NAME,
              'attachment': [{'type': 'Link', 'href': url}]}
    fields.update(extra)
    return _update(**fields)


def _not_an_image(http_mock, url, content_type='text/html'):
    """Answer the HEAD that asks whether `url` is an image: it is not."""
    http_mock.head(url).respond(200, headers={'Content-Type': content_type})


def _thumbnail_is_fetched(http_mock, url):
    """Answer the GET for the thumbnail with a 404. For a url that is itself the image, use `_taken`."""
    http_mock.get(url).respond(404)


def _opengraph_page(http_mock, url, **tags):
    """Serve `url` as an HTML page with `tags` as opengraph elements. '_' in a tag's name becomes ':', so
    `og_image_url` is `og:image:url`.
    """
    meta = ''.join(f'<meta property="{name.replace("_", ":")}" content="{value}">'
                   for name, value in tags.items())
    http_mock.get(url).respond(200, headers={'Content-Type': 'text/html'},
                               text=f'<html><head>{meta}</head><body></body></html>')


def _unreadable_page(http_mock, url):
    """Serve `url` as a 404, so no opengraph data can be read."""
    http_mock.get(url).respond(404)


class TestUrlChangeGate:

    def test_an_update_that_repeats_the_current_url_leaves_the_image_alone(
            self, app, db_session, redis_lock_only_double):
        """The seeded image shows it: `post.url` would be the same either way."""
        post = _seed_link_post()
        old_id = _attach_banner(post, EXISTING_IMAGE)

        update_post_from_activity(post, _attachment_update(
            {'type': 'Document', 'url': SEEDED_URL}))

        db.session.expire_all()
        assert post.url == SEEDED_URL
        assert post.image_id == old_id
        assert File.query.count() == 1
        assert db.session.get(File, old_id).source_url == EXISTING_IMAGE


class TestUrlChangeImageUrl:
    """A url that is an image: the post becomes an image post, with a `File` made from the url."""

    def test_an_image_url_takes_the_first_attachment_s_name_as_alt_text(
            self, app, db_session, http_mock, redis_lock_only_double):
        """The first image supplies the url and its alt text, as a Create takes them. The second makes the post a
        gallery.
        """
        post = _seed_link_post()
        _taken(http_mock, CHANGED_IMAGE_URL)

        update_post_from_activity(post, _attachment_update(
            {'type': 'Image', 'url': CHANGED_IMAGE_URL, 'name': ATTACHMENT_ALT},
            {'type': 'Image', 'url': UNTAKEN_URL, 'name': UNTAKEN_ALT}))

        db.session.expire_all()
        assert post.url == CHANGED_IMAGE_URL
        assert post.type == POST_TYPE_GALLERY
        image = db.session.get(File, post.image_id)
        assert image.source_url == CHANGED_IMAGE_URL
        assert image.alt_text == ATTACHMENT_ALT
        assert [(file.source_url, file.alt_text) for file in post.gallery_pictures()] == [
            (CHANGED_IMAGE_URL, ATTACHMENT_ALT), (UNTAKEN_URL, UNTAKEN_ALT)]

    def test_an_image_with_no_url_does_not_stop_the_walk(self, app, db_session, http_mock, redis_lock_only_double):
        post = _seed_link_post()
        _taken(http_mock, CHANGED_IMAGE_URL)

        update_post_from_activity(post, _attachment_update(
            {'type': 'Image', 'url': '', 'name': UNTAKEN_ALT},
            {'type': 'Image', 'url': CHANGED_IMAGE_URL, 'name': ATTACHMENT_ALT}))

        db.session.expire_all()
        assert post.url == CHANGED_IMAGE_URL and post.type == POST_TYPE_IMAGE

    def test_alt_text_longer_than_the_column_is_cut_to_it(self, app, db_session, http_mock, redis_lock_only_double):
        """A longer caption used to fail at commit and lose the Update."""
        post = _seed_link_post()
        _taken(http_mock, CHANGED_IMAGE_URL)

        update_post_from_activity(post, _attachment_update(
            {'type': 'Image', 'url': CHANGED_IMAGE_URL, 'name': 'a' * 4600}))

        db.session.expire_all()
        assert db.session.get(File, post.image_id).alt_text == 'a' * 1500

    def test_alt_text_that_is_not_a_string_is_not_stored(self, app, db_session, http_mock, redis_lock_only_double):
        post = _seed_link_post()
        _taken(http_mock, CHANGED_IMAGE_URL)

        update_post_from_activity(post, _attachment_update(
            {'type': 'Image', 'url': CHANGED_IMAGE_URL, 'name': {'en': 'a caption'}}))

        db.session.expire_all()
        assert db.session.get(File, post.image_id).alt_text is None

    def test_an_attachment_whose_name_is_null_leaves_the_alt_text_unset(
            self, app, db_session, http_mock, redis_lock_only_double):
        """A null `name` must not stop the image from being stored. The assertion on the alt text proves little: None
        is also what an unset column holds.
        """
        post = _seed_link_post()
        _taken(http_mock, CHANGED_IMAGE_URL)

        update_post_from_activity(post, _attachment_update(
            {'type': 'Image', 'url': CHANGED_IMAGE_URL, 'name': None}))

        db.session.expire_all()
        assert post.type == POST_TYPE_IMAGE
        image = db.session.get(File, post.image_id)
        assert image.source_url == CHANGED_IMAGE_URL
        assert image.alt_text is None


class TestUrlChangeObjectImage:
    """A url that is not an image, on an object that brings its own thumbnail in `image`. Without one, the linked page
    is read for opengraph tags.
    """

    def test_the_object_s_own_image_url_becomes_the_thumbnail(
            self, app, db_session, http_mock, redis_lock_only_double):
        """No route is served for the linked page itself, as it must not be fetched for a thumbnail."""
        post = _seed_image_typed_post()
        _not_an_image(http_mock, CHANGED_LINK_URL)
        _thumbnail_is_fetched(http_mock, OBJECT_IMAGE_URL)

        update_post_from_activity(post, _linked_update(
            CHANGED_LINK_URL, image={'url': OBJECT_IMAGE_URL}))

        db.session.expire_all()
        assert post.url == CHANGED_LINK_URL
        assert post.type == POST_TYPE_LINK
        assert db.session.get(File, post.image_id).source_url == OBJECT_IMAGE_URL

    def test_an_object_image_with_no_url_falls_through_to_opengraph(
            self, app, db_session, http_mock, redis_lock_only_double):
        """Reading the missing url would raise, so the guard has to be there."""
        post = _seed_image_typed_post()
        _not_an_image(http_mock, CHANGED_LINK_URL)
        _opengraph_page(http_mock, CHANGED_LINK_URL,
                        og_title=OG_TITLE, og_image=OG_IMAGE_URL)
        _thumbnail_is_fetched(http_mock, OG_IMAGE_URL)

        update_post_from_activity(post, _linked_update(
            CHANGED_LINK_URL, image={'type': 'Image'}))

        db.session.expire_all()
        assert post.type == POST_TYPE_LINK
        assert db.session.get(File, post.image_id).source_url == OG_IMAGE_URL


class TestUrlChangeOpengraphFallback:
    """With no thumbnail from the peer, the linked page is fetched and its opengraph tags are read: `og:image`, or
    `og:image:url` when that is absent.

    The tests that find no usable image give the post one first. The old image goes only when a new one takes its
    place, and only a post that has one can show that.
    """

    def test_og_image_wins_over_og_image_url(self, app, db_session, http_mock,
                                             redis_lock_only_double):
        """The page has both tags. The alt text is `og:title`."""
        post = _seed_image_typed_post()
        _not_an_image(http_mock, CHANGED_LINK_URL)
        _opengraph_page(http_mock, CHANGED_LINK_URL, og_title=OG_TITLE,
                        og_image=OG_IMAGE_URL,
                        og_image_url=OG_IMAGE_URL_TAG_URL)
        _thumbnail_is_fetched(http_mock, OG_IMAGE_URL)

        update_post_from_activity(post, _linked_update(CHANGED_LINK_URL))

        db.session.expire_all()
        assert post.url == CHANGED_LINK_URL
        assert post.type == POST_TYPE_LINK
        image = db.session.get(File, post.image_id)
        assert image.source_url == OG_IMAGE_URL
        assert image.alt_text == OG_TITLE

    def test_og_image_url_is_taken_when_og_image_is_absent(
            self, app, db_session, http_mock, redis_lock_only_double):
        post = _seed_image_typed_post()
        _not_an_image(http_mock, CHANGED_LINK_URL)
        _opengraph_page(http_mock, CHANGED_LINK_URL, og_title=OG_TITLE,
                        og_image_url=OG_IMAGE_URL_TAG_URL)
        _thumbnail_is_fetched(http_mock, OG_IMAGE_URL_TAG_URL)

        update_post_from_activity(post, _linked_update(CHANGED_LINK_URL))

        db.session.expire_all()
        assert post.type == POST_TYPE_LINK
        assert db.session.get(File, post.image_id).source_url == OG_IMAGE_URL_TAG_URL

    def test_an_og_image_that_is_a_bare_path_is_rejected(
            self, app, db_session, http_mock, redis_lock_only_double):
        """A path has no host, so it can't be fetched. No image route is registered, because nothing may be fetched."""
        post = _seed_image_typed_post()
        old_id = _attach_banner(post, EXISTING_IMAGE)
        _not_an_image(http_mock, CHANGED_LINK_URL)
        _opengraph_page(http_mock, CHANGED_LINK_URL, og_title=OG_TITLE,
                        og_image=OG_RELATIVE_IMAGE)

        update_post_from_activity(post, _linked_update(CHANGED_LINK_URL))

        db.session.expire_all()
        assert post.type == POST_TYPE_LINK
        assert post.image_id == old_id
        assert File.query.count() == 1
        assert db.session.get(File, old_id).source_url == EXISTING_IMAGE

    def test_a_page_carrying_no_og_image_leaves_the_existing_image_row_alone(
            self, app, db_session, http_mock, redis_lock_only_double):
        """The page was read and has other tags, unlike in the next test, where there is no opengraph data at all."""
        post = _seed_image_typed_post()
        old_id = _attach_banner(post, EXISTING_IMAGE)
        _not_an_image(http_mock, CHANGED_LINK_URL)
        _opengraph_page(http_mock, CHANGED_LINK_URL, og_title=OG_TITLE)

        update_post_from_activity(post, _linked_update(CHANGED_LINK_URL))

        db.session.expire_all()
        assert post.type == POST_TYPE_LINK
        assert post.image_id == old_id
        assert File.query.count() == 1
        assert db.session.get(File, old_id).source_url == EXISTING_IMAGE

    def test_a_page_that_cannot_be_read_leaves_the_existing_image_row_alone(
            self, app, db_session, http_mock, redis_lock_only_double):
        """`opengraph_parse` returns False for a page that is not a 200, and False has no tags to read."""
        post = _seed_image_typed_post()
        old_id = _attach_banner(post, EXISTING_IMAGE)
        _not_an_image(http_mock, CHANGED_LINK_URL)
        _unreadable_page(http_mock, CHANGED_LINK_URL)

        update_post_from_activity(post, _linked_update(CHANGED_LINK_URL))

        db.session.expire_all()
        assert post.type == POST_TYPE_LINK
        assert post.image_id == old_id
        assert File.query.count() == 1
        assert db.session.get(File, old_id).source_url == EXISTING_IMAGE


class TestUrlChangeTypeClassification:
    """A url on a video hosting site or with a video extension makes a video post, any other a link post. Both Updates
    bring a thumbnail, so that no page is read. The tests above cover the link side.
    """

    def test_a_video_hosting_site_url_becomes_a_video_post(
            self, app, db_session, http_mock, redis_lock_only_double):
        post = _seed_link_post()
        _not_an_image(http_mock, CHANGED_VIDEO_SITE_URL)
        _thumbnail_is_fetched(http_mock, OBJECT_IMAGE_URL)

        update_post_from_activity(post, _linked_update(
            CHANGED_VIDEO_SITE_URL, image={'url': OBJECT_IMAGE_URL}))

        db.session.expire_all()
        assert post.url == CHANGED_VIDEO_SITE_URL
        assert post.type == POST_TYPE_VIDEO

    def test_a_video_file_url_becomes_a_video_post(
            self, app, db_session, http_mock, redis_lock_only_double):
        """Such a file is on no known hosting site, so only its extension tells."""
        post = _seed_link_post()
        _not_an_image(http_mock, CHANGED_VIDEO_FILE_URL, content_type='video/mp4')
        _thumbnail_is_fetched(http_mock, OBJECT_IMAGE_URL)

        update_post_from_activity(post, _linked_update(
            CHANGED_VIDEO_FILE_URL, image={'url': OBJECT_IMAGE_URL}))

        db.session.expire_all()
        assert post.url == CHANGED_VIDEO_FILE_URL
        assert post.type == POST_TYPE_VIDEO


class TestUrlChangeOldImage:

    def test_the_old_image_row_is_deleted_when_a_new_thumbnail_replaces_it(
            self, app, db_session, http_mock, redis_lock_only_double):
        """The rows are told apart by `source_url`; the ids are only checked to differ."""
        post = _seed_image_typed_post()
        old_id = _attach_banner(post, EXISTING_IMAGE)
        _not_an_image(http_mock, CHANGED_LINK_URL)
        _thumbnail_is_fetched(http_mock, OBJECT_IMAGE_URL)

        update_post_from_activity(post, _linked_update(
            CHANGED_LINK_URL, image={'url': OBJECT_IMAGE_URL}))

        db.session.expire_all()
        new_id = post.image_id
        assert new_id is not None
        assert len({old_id, new_id}) == 2
        assert db.session.get(File, new_id).source_url == OBJECT_IMAGE_URL
        assert File.query.filter_by(id=old_id).count() == 0
        assert File.query.count() == 1


class TestUrlChangeThumbnailRespectsTheCachingSetting:
    """A thumbnail is made only when `cache_remote_images_locally` is on, or any peer could make this instance fetch
    any url. `make_image_sizes` is replaced here because it swallows its own errors, so a fetch that should not happen
    would leave no trace.
    """

    def _record_thumbnailing(self, monkeypatch):
        calls = []
        monkeypatch.setattr('app.activitypub.util.make_image_sizes',
                            lambda *args, **kwargs: calls.append(args))
        return calls

    def test_no_thumbnail_is_made_when_remote_image_caching_is_off(
            self, app, db_session, http_mock, redis_lock_only_double, monkeypatch):
        post = _seed_image_typed_post()
        _not_an_image(http_mock, CHANGED_LINK_URL)
        set_setting('cache_remote_images_locally', False)
        calls = self._record_thumbnailing(monkeypatch)

        update_post_from_activity(post, _linked_update(
            CHANGED_LINK_URL, image={'url': OBJECT_IMAGE_URL}))

        db.session.expire_all()
        assert db.session.get(File, post.image_id).source_url == OBJECT_IMAGE_URL
        assert calls == []

    def test_a_thumbnail_is_made_when_remote_image_caching_is_on(
            self, app, db_session, http_mock, redis_lock_only_double, monkeypatch):
        post = _seed_image_typed_post()
        _not_an_image(http_mock, CHANGED_LINK_URL)
        calls = self._record_thumbnailing(monkeypatch)

        update_post_from_activity(post, _linked_update(
            CHANGED_LINK_URL, image={'url': OBJECT_IMAGE_URL}))

        db.session.expire_all()
        assert calls == [(post.image_id, 170, 512, 'posts')]


class TestUrlChangeYoutubeFixup:
    """For a youtube url `fixup_url` returns a thumbnail url and an embed url that differ from the url the peer sent.
    For any other site all three are the same, so only these tests can tell which one the code used where.

    These urls leave PEER, so the post also moves to a new domain. That domain notifies nobody.
    """

    def test_a_timestamped_youtube_link_is_stored_as_its_embed_url(
            self, app, db_session, http_mock, redis_lock_only_double):
        """Each url has one use: the HEAD goes to the peer's url, the opengraph page is read from the thumbnail url,
        and the embed url is stored.
        """
        post = _seed_link_post()
        _not_an_image(http_mock, YOUTUBE_WATCH_URL)
        _opengraph_page(http_mock, YOUTUBE_THUMBNAIL_URL,
                        og_title=OG_TITLE, og_image=OG_IMAGE_URL)
        _thumbnail_is_fetched(http_mock, OG_IMAGE_URL)

        update_post_from_activity(post, _linked_update(YOUTUBE_WATCH_URL))

        db.session.expire_all()
        assert post.url == YOUTUBE_EMBED_URL
        assert post.type == POST_TYPE_VIDEO
        assert db.session.get(File, post.image_id).source_url == OG_IMAGE_URL

    def test_an_image_on_a_youtube_domain_is_stored_from_the_url_the_peer_sent(
            self, app, db_session, http_mock, redis_lock_only_double):
        """No real image is served from there, but it is the only case where the image branch can tell the three urls
        apart: the post stores the embed url, the `File` the peer's own.
        """
        post = _seed_link_post()
        _taken(http_mock, YOUTUBE_IMAGE_URL)

        update_post_from_activity(post, _linked_update(YOUTUBE_IMAGE_URL))

        db.session.expire_all()
        assert post.url == YOUTUBE_IMAGE_EMBED_URL
        assert post.type == POST_TYPE_IMAGE
        assert db.session.get(File, post.image_id).source_url == YOUTUBE_IMAGE_URL


# A url on a domain that is not PEER, so the post changes domain
SUSPICIOUS_DOMAIN = 'suspicious.example'
SUSPICIOUS_URL = f'https://{SUSPICIOUS_DOMAIN}/changed/article'

# A url with no host that is still accepted: http(s) urls without one are refused. `domain_from_url` returns None for
# it.
HOSTLESS_URL = 'magnet:?xt=urn:btih:0123456789abcdef'

# `make_post` sets no body, and no Update in this file sends `content`
SEEDED_BODY = 'the body the peer posted before this Update'

# Neither 0, the default, nor 1, which an unseeded row would count up to
SEEDED_POST_COUNT = 7

# How many posts come before the one under test. It moves that post's id clear of the ids of the community, users,
# image and domains, which are small and the same in every run, so that `targets['post_id']` can't match by accident.
DECOY_POSTS = 4

# A role id that is neither ROLE_ADMIN nor ROLE_STAFF
ORDINARY_ROLE = 9


def _seed_suspicious_post():
    """`_seed_link_post`'s post, with a body and an id nothing else shares (see DECOY_POSTS). None of the earlier
    posts can become a cross-post of it. It has no domain; a test that needs one sets it.
    """
    seed = _seed_link_post()
    for n in range(DECOY_POSTS - 1):
        make_post(seed.community, seed.author,
                  ap_id=f'https://{PEER}/objects/decoy-{n}')
    post = make_post(seed.community, seed.author,
                     ap_id=f'https://{PEER}/objects/measured')
    post.type = POST_TYPE_LINK
    post.url = SEEDED_URL
    post.body = SEEDED_BODY
    db.session.commit()
    return post


def _suspicious_domain(notify_mods=False, notify_admins=False, banned=False):
    """The `Domain` row for SUSPICIOUS_URL, with everything these tests read set explicitly."""
    domain = make_domain(SUSPICIOUS_DOMAIN)
    domain.notify_mods = notify_mods
    domain.notify_admins = notify_admins
    domain.banned = banned
    domain.post_count = SEEDED_POST_COUNT
    db.session.commit()
    return domain


def _make_admin(user, role_id=None):
    """Give `user` the built-in Admin role, or the role `role_id`, which is created if needed and makes nobody an
    admin. User 1 is an admin without any role, so the admin tests count it among the recipients.
    """
    role = admin_role() if role_id is None else db.session.get(Role, role_id)
    if role is None:
        role = Role(id=role_id, name=f'role-{role_id}')
        db.session.add(role)
        db.session.commit()
    user.roles.append(role)
    db.session.commit()


def _make_moderator(post, name, local=True):
    """A new `User` who moderates `post`'s community; `make_community` creates no moderators. Only a local moderator
    is notified.
    """
    moderator = make_user(None if local else post.author.instance, name, local=local)
    make_community_member(moderator, post.community, is_moderator=True)
    return moderator


def _seed_cross_post(post, name, url, cross_posts=None):
    """Another `Post` in `post`'s community linking to `url`. `cross_posts` is NULL, as for a post never matched to
    others, unless the caller passes a list.
    """
    partner = make_post(post.community, post.author,
                        ap_id=f'https://{PEER}/objects/{name}')
    partner.url = url
    partner.cross_posts = cross_posts
    db.session.commit()
    return partner


class TestSuspiciousDomainNotifications:
    """Who is told when a post moves to a domain that is set to notify moderators or admins. The new url is an image,
    the shortest way through the url change. The notification's author is always user 1.
    """

    def test_a_remote_moderator_is_not_notified(
            self, app, db_session, http_mock, redis_lock_only_double):
        """A remote moderator could never see the notification."""
        post = _seed_suspicious_post()
        local_mod = _make_moderator(post, 'the_local_moderator')
        remote_mod = _make_moderator(post, 'the_remote_moderator', local=False)
        assert remote_mod.ap_id is not None
        _suspicious_domain(notify_mods=True)
        _taken(http_mock, SUSPICIOUS_URL)

        update_post_from_activity(post, _linked_update(SUSPICIOUS_URL))

        assert [n.user_id for n in Notification.query.all()] == [local_mod.id]

    def test_a_moderator_is_notified_when_the_new_domain_notifies_mods(
            self, app, db_session, http_mock, redis_lock_only_double):
        """`orig_post_title` is the title from the Update: the head stores it before the domain is looked at."""
        post = _seed_suspicious_post()
        moderator = _make_moderator(post, 'the_moderator')
        domain = _suspicious_domain(notify_mods=True)
        _taken(http_mock, SUSPICIOUS_URL)

        update_post_from_activity(post, _linked_update(SUSPICIOUS_URL))

        db.session.expire_all()
        others = {post.community_id, post.user_id, post.image_id, domain.id,
                  moderator.id}
        assert len(others | {post.id}) == len(others) + 1

        rows = Notification.query.all()
        assert len(rows) == 1
        assert rows[0].user_id == moderator.id
        assert rows[0].author_id == 1
        assert rows[0].title == 'Suspicious content'
        assert rows[0].url == post.ap_id
        assert rows[0].notif_type == NOTIF_REPORT
        assert rows[0].subtype == 'post_from_suspicious_domain'
        # the notification's template prints suspect_user_user_name as the post's author
        assert rows[0].targets == {'gen': '0',
                                   'post_id': post.id,
                                   'orig_post_title': UPDATE_NAME,
                                   'orig_post_body': SEEDED_BODY,
                                   'orig_post_domain': SUSPICIOUS_DOMAIN,
                                   'suspect_user_id': post.user_id,
                                   'suspect_user_user_name': post.author.ap_id}

    def test_an_admin_holding_the_admin_role_is_notified(
            self, app, db_session, http_mock, redis_lock_only_double):
        """The moderator is there to be passed over, as the domain notifies admins only."""
        post = _seed_suspicious_post()
        moderator = _make_moderator(post, 'the_moderator')
        admin = make_user(post.author.instance, 'the_admin')
        _make_admin(admin)
        domain = _suspicious_domain(notify_admins=True)
        _taken(http_mock, SUSPICIOUS_URL)

        update_post_from_activity(post, _linked_update(SUSPICIOUS_URL))

        db.session.expire_all()
        others = {post.community_id, post.user_id, post.image_id, domain.id,
                  moderator.id, admin.id}
        assert len(others | {post.id}) == len(others) + 1

        # user 1 is always a site admin and is told as well
        assert Notification.query.filter_by(user_id=1).count() == 1
        rows = Notification.query.filter(Notification.user_id != 1).all()
        assert len(rows) == 1
        assert rows[0].user_id == admin.id
        assert rows[0].author_id == 1
        assert rows[0].title == 'Suspicious content'
        assert rows[0].url == post.ap_id
        assert rows[0].notif_type == NOTIF_REPORT
        assert rows[0].subtype == 'post_from_suspicious_domain'
        assert rows[0].targets == {'gen': '0',
                                   'post_id': post.id,
                                   'orig_post_title': UPDATE_NAME,
                                   'orig_post_body': SEEDED_BODY,
                                   'orig_post_domain': SUSPICIOUS_DOMAIN,
                                   'suspect_user_id': post.user_id,
                                   'suspect_user_user_name': post.author.ap_id}

    def test_user_one_is_notified_as_an_admin_without_holding_the_admin_role(
            self, app, db_session, http_mock, redis_lock_only_double):
        """User 1 holds only an ordinary role, so nothing but its id makes it an admin. The bystander has no role and
        gets nothing.
        """
        post = _seed_suspicious_post()
        owner = db.session.get(User, 1)
        _make_admin(owner, role_id=ORDINARY_ROLE)
        bystander = make_user(post.author.instance, 'no_role_at_all')
        _suspicious_domain(notify_admins=True)
        _taken(http_mock, SUSPICIOUS_URL)

        update_post_from_activity(post, _linked_update(SUSPICIOUS_URL))

        db.session.expire_all()
        assert len({owner.id, bystander.id}) == 2
        rows = Notification.query.all()
        assert len(rows) == 1
        assert rows[0].user_id == owner.id
        assert rows[0].subtype == 'post_from_suspicious_domain'
        assert Notification.query.filter_by(user_id=bystander.id).count() == 0

    def test_an_admin_who_also_moderates_the_community_is_notified_once(
            self, app, db_session, http_mock, redis_lock_only_double):
        """The plain admin shows that the admin loop ran; otherwise one notification for the moderator would prove
        nothing.
        """
        post = _seed_suspicious_post()
        mod_admin = _make_moderator(post, 'moderator_and_admin')
        _make_admin(mod_admin)
        plain_admin = make_user(post.author.instance, 'admin_only')
        _make_admin(plain_admin)
        _suspicious_domain(notify_mods=True, notify_admins=True)
        _taken(http_mock, SUSPICIOUS_URL)

        update_post_from_activity(post, _linked_update(SUSPICIOUS_URL))

        db.session.expire_all()
        assert len({mod_admin.id, plain_admin.id}) == 2
        assert Notification.query.filter_by(user_id=mod_admin.id).count() == 1
        assert Notification.query.filter_by(user_id=plain_admin.id).count() == 1
        # user 1 is always a site admin and is told as well
        assert Notification.query.filter_by(user_id=1).count() == 1
        assert Notification.query.count() == 3

    def test_a_domain_that_notifies_nobody_still_takes_the_post(
            self, app, db_session, http_mock, redis_lock_only_double):
        """A moderator and an admin exist, so there was somebody to tell. The new domain shows that the block ran."""
        post = _seed_suspicious_post()
        moderator = _make_moderator(post, 'the_moderator')
        admin = make_user(post.author.instance, 'the_admin')
        _make_admin(admin)
        domain = _suspicious_domain()
        _taken(http_mock, SUSPICIOUS_URL)

        update_post_from_activity(post, _linked_update(SUSPICIOUS_URL))

        db.session.expire_all()
        assert len({moderator.id, admin.id}) == 2
        assert Notification.query.count() == 0
        assert post.domain_id == domain.id


class TestSuspiciousDomainTargetsSerialisation:
    """`Notification.targets` is a JSON column, so it must hold the new domain's name and not the `Domain` object,
    which can't be serialised. The post already has a domain here, because the object in question used to be the
    post's old domain. The failure came at commit and left the Update half applied.
    """

    def test_the_moderator_row_cannot_be_serialised_for_a_post_with_a_domain(
            self, app, db_session, http_mock, redis_lock_only_double):
        """Every write of the Update is asserted, not only the notification."""
        post = _seed_suspicious_post()
        _make_moderator(post, 'the_moderator')
        new_domain = _suspicious_domain(notify_mods=True)
        old_domain = make_domain(PEER)
        post.domain_id = old_domain.id
        db.session.commit()
        _taken(http_mock, SUSPICIOUS_URL)

        update_post_from_activity(post, _linked_update(SUSPICIOUS_URL))

        assert len({old_domain.id, new_domain.id}) == 2
        assert Notification.query.count() == 1
        assert post.title == UPDATE_NAME
        assert post.url == SUSPICIOUS_URL
        assert post.type == POST_TYPE_IMAGE
        assert post.domain_id == new_domain.id
        assert new_domain.post_count == SEEDED_POST_COUNT + 1
        assert post.image_id is not None
        assert File.query.count() == 1
        assert File.query.first().source_url == SUSPICIOUS_URL
        targets = Notification.query.one().targets
        assert targets['orig_post_domain'] == new_domain.name
        assert targets['orig_post_title'] == UPDATE_NAME
        assert 'suspect_user_user_name' in targets


    def test_the_admin_row_cannot_be_serialised_for_a_post_with_a_domain(
            self, app, db_session, http_mock, redis_lock_only_double):
        post = _seed_suspicious_post()
        admin = make_user(post.author.instance, 'the_admin')
        _make_admin(admin)
        new_domain = _suspicious_domain(notify_admins=True)
        old_domain = make_domain(PEER)
        post.domain_id = old_domain.id
        db.session.commit()
        _taken(http_mock, SUSPICIOUS_URL)

        update_post_from_activity(post, _linked_update(SUSPICIOUS_URL))

        # user 1 is always a site admin and is told as well
        assert Notification.query.count() == 2
        assert post.domain_id == new_domain.id
        targets = Notification.query.filter_by(user_id=admin.id).one().targets
        assert targets['orig_post_domain'] == new_domain.name
        assert targets['orig_post_title'] == UPDATE_NAME


class TestBannedNewDomain:

    def test_a_banned_new_domain_stops_the_update_before_the_url_changes(
            self, app, db_session, redis_lock_only_double):
        """The title still changes, but the url does not: the function commits what the head wrote and returns before
        the url is touched. No HTTP route is served, as nothing may be fetched.
        """
        post = _seed_suspicious_post()
        moderator = _make_moderator(post, 'the_moderator')
        domain = _suspicious_domain(notify_mods=True, banned=True)

        update_post_from_activity(post, _linked_update(SUSPICIOUS_URL))

        db.session.expire_all()
        assert len({post.id, moderator.id, domain.id}) == 3
        assert post.title == UPDATE_NAME
        assert post.url == SEEDED_URL
        assert post.type == POST_TYPE_LINK
        assert post.domain_id is None
        assert domain.post_count == SEEDED_POST_COUNT
        assert Notification.query.count() == 0


class TestSuspiciousDomainReassignment:
    """The new domain is stored on the post and its `post_count` goes up."""

    def test_the_new_domain_takes_the_post_and_counts_it(
            self, app, db_session, http_mock, redis_lock_only_double):
        """The old domain's count is not lowered. The test records that; it does not say that it should be so."""
        post = _seed_suspicious_post()
        new_domain = _suspicious_domain()
        old_domain = make_domain(PEER)
        old_domain.post_count = SEEDED_POST_COUNT
        post.domain_id = old_domain.id
        db.session.commit()
        _taken(http_mock, SUSPICIOUS_URL)

        update_post_from_activity(post, _linked_update(SUSPICIOUS_URL))

        db.session.expire_all()
        assert len({old_domain.id, new_domain.id}) == 2
        assert post.domain_id == new_domain.id
        assert new_domain.post_count == SEEDED_POST_COUNT + 1
        assert old_domain.post_count == SEEDED_POST_COUNT

    def test_a_url_change_inside_the_same_domain_leaves_the_block_out(
            self, app, db_session, http_mock, redis_lock_only_double):
        """The domain notifies moderators and one exists, so a wrong comparison would show as a notification."""
        post = _seed_suspicious_post()
        moderator = _make_moderator(post, 'the_moderator')
        domain = make_domain(PEER)
        domain.notify_mods = True
        domain.post_count = SEEDED_POST_COUNT
        db.session.commit()
        _taken(http_mock, CHANGED_IMAGE_URL)

        update_post_from_activity(post, _linked_update(CHANGED_IMAGE_URL))

        db.session.expire_all()
        assert post.url == CHANGED_IMAGE_URL
        assert Notification.query.filter_by(user_id=moderator.id).count() == 0
        assert Notification.query.count() == 0
        assert domain.post_count == SEEDED_POST_COUNT
        assert post.domain_id is None

    def test_a_hostless_new_url_leaves_the_block_out(
            self, app, db_session, http_mock, redis_lock_only_double, monkeypatch):
        """There is no domain to read the settings from. The post's old domain is real, so only the check for a new
        one keeps the block out.

        The stubbed HEAD answers '', as for any request that fails. The type can't show that the url change ran, since
        it was a link post before; the url does.
        """
        post = _seed_suspicious_post()
        _make_moderator(post, 'the_moderator')
        domain = make_domain(PEER)
        domain.notify_mods = True
        domain.notify_admins = True
        domain.post_count = SEEDED_POST_COUNT
        db.session.commit()
        monkeypatch.setattr('app.utils.mime_type_using_head', lambda url: '')

        update_post_from_activity(post, _linked_update(HOSTLESS_URL))

        db.session.expire_all()
        assert post.url == HOSTLESS_URL
        assert post.image_id is None
        assert Notification.query.count() == 0
        assert domain.post_count == SEEDED_POST_COUNT
        assert post.domain_id is None


class TestUrlChangeCrossPosts:
    """A post that was matched to others with the same url is matched again when its url changes. The new url is on
    PEER too, so no domain change is involved.
    """

    def test_a_changed_url_is_re_matched_against_the_other_posts(
            self, app, db_session, http_mock, redis_lock_only_double):
        """One partner has the old url and one the new, to tell unlinking from linking."""
        post = _seed_suspicious_post()
        old_partner = _seed_cross_post(post, 'old-partner', SEEDED_URL,
                                       [post.id])
        new_partner = _seed_cross_post(post, 'new-partner', CHANGED_IMAGE_URL)
        post.cross_posts = [old_partner.id]
        db.session.commit()
        _taken(http_mock, CHANGED_IMAGE_URL)

        update_post_from_activity(post, _linked_update(CHANGED_IMAGE_URL))

        db.session.expire_all()
        assert len({post.id, old_partner.id, new_partner.id}) == 3
        assert post.cross_posts == [new_partner.id]
        assert db.session.get(Post, old_partner.id).cross_posts == []
        assert db.session.get(Post, new_partner.id).cross_posts == [post.id]

    def test_a_post_that_has_never_been_matched_is_left_unmatched(
            self, app, db_session, http_mock, redis_lock_only_double):
        """The new partner has the same url, so matching anyway would link the two."""
        post = _seed_suspicious_post()
        new_partner = _seed_cross_post(post, 'new-partner', CHANGED_IMAGE_URL)
        _taken(http_mock, CHANGED_IMAGE_URL)

        update_post_from_activity(post, _linked_update(CHANGED_IMAGE_URL))

        db.session.expire_all()
        assert len({post.id, new_partner.id}) == 2
        assert post.cross_posts is None
        assert db.session.get(Post, new_partner.id).cross_posts is None


class TestUrlClearedToArticle:
    """An Update without an attachment clears the url and makes the post an article. Nothing is fetched on this path."""

    def test_an_update_with_no_url_clears_the_post_s_image(
            self, app, db_session, redis_lock_only_double):
        post = _seed_suspicious_post()
        old_id = _attach_banner(post, EXISTING_IMAGE)

        update_post_from_activity(post, _update(type='Page', name=UPDATE_NAME))

        db.session.expire_all()
        assert post.type == POST_TYPE_ARTICLE
        assert post.url is None
        assert post.image_id is None
        assert File.query.filter_by(id=old_id).count() == 0
        assert File.query.count() == 0

    def test_a_post_that_loses_its_url_is_unmatched_from_its_cross_posts(
            self, app, db_session, redis_lock_only_double):
        """Both sides are unlinked, although the post has no url left to match on."""
        post = _seed_suspicious_post()
        partner = _seed_cross_post(post, 'partner', SEEDED_URL, [post.id])
        post.cross_posts = [partner.id]
        db.session.commit()

        update_post_from_activity(post, _update(type='Page', name=UPDATE_NAME))

        db.session.expire_all()
        assert len({post.id, partner.id}) == 2
        assert post.url is None
        assert post.cross_posts == []
        assert db.session.get(Post, partner.id).cross_posts == []


# A url for an event post, which `_seed_event_post` does not give one. An event that arrives with a Link attachment is
# stored like this.
EVENT_LINK_URL = f'https://{PEER}/events/1/page'

# An `href` that `urlparse` refuses (an unbalanced IPv6 bracket)
UNPARSEABLE_HREF = f'https://{PEER}[abc'


class TestEventUrlIsItsOwnNewUrl:
    """An event post keeps the url it has when an Update brings none, or one that can't be stored. Nothing else in the
    Update shows that the function ran, so the title is asserted too.
    """

    def test_an_event_with_a_url_and_no_attachment_keeps_both_url_and_type(
            self, app, db_session, redis_lock_only_double):
        post, _event = _seed_event_post()
        post.url = EVENT_LINK_URL
        db.session.commit()

        update_post_from_activity(post, _event_update())

        db.session.expire_all()
        assert post.title == 'an event'
        assert post.url == EVENT_LINK_URL
        assert post.type == POST_TYPE_EVENT

    def test_an_event_whose_attachment_url_will_not_parse_keeps_its_own_url(
            self, app, db_session, redis_lock_only_double):
        post, _event = _seed_event_post()
        post.url = EVENT_LINK_URL
        db.session.commit()

        update_post_from_activity(post, _event_update(
            attachment=[{'type': 'Link', 'href': UNPARSEABLE_HREF}]))

        db.session.expire_all()
        assert post.title == 'an event'
        assert post.url == EVENT_LINK_URL
        assert post.type == POST_TYPE_EVENT


class TestUnparseableAttachmentUrlOnANonEvent:
    """An attachment url that can't be stored leaves the post's own url in place; this is the same for a link post as
    for the event above.
    """

    def test_an_unparseable_attachment_url_keeps_a_link_posts_url(
            self, app, db_session, redis_lock_only_double):
        post = _seed_link_post()

        update_post_from_activity(post, _attachment_update(
            {'type': 'Link', 'href': UNPARSEABLE_HREF}))

        db.session.expire_all()
        assert post.title == UPDATE_NAME
        assert post.url == SEEDED_URL
        assert post.type == POST_TYPE_LINK


class TestUrllessPostGainsADomain:
    """A post without a url has no old domain to compare with."""

    def test_a_post_with_no_url_takes_the_new_domain(
            self, app, db_session, http_mock, redis_lock_only_double):
        post = _seed_suspicious_post()
        post.url = None
        db.session.commit()
        new_domain = _suspicious_domain()
        _taken(http_mock, SUSPICIOUS_URL)

        update_post_from_activity(post, _linked_update(SUSPICIOUS_URL))

        db.session.expire_all()
        assert post.url == SUSPICIOUS_URL
        assert post.domain_id == new_domain.id
        assert new_domain.post_count == SEEDED_POST_COUNT + 1
        assert Notification.query.count() == 0
