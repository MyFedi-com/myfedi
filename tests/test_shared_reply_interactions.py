"""Voting on a reply, bookmarking it, subscribing to it, and its author deleting and restoring it.

The API arm needs no request context, only a local user's bearer token. The web arm reads `current_user`, so it runs
under `web_ctx`. A test that renders a template, or asks `can_downvote`, needs a Site row from `make_site()`.

Every completed vote writes a redis key that outlives the test, so voting tests clear it in a `finally` with
`_clear_votes_cast`.
"""

from datetime import date
from types import SimpleNamespace

import pytest
from flask import get_flashed_messages
from werkzeug.exceptions import HTTPException

from app import db
from app.constants import SRC_API, SRC_PLD, SRC_WEB
from app.models import NotificationSubscription, PostReplyBookmark, PostReplyVote
from app.shared.reply import (
    bookmark_reply, delete_reply, extra_rate_limit_check, remove_bookmark_reply,
    restore_reply, subscribe_reply, vote_for_reply,
)
from tests.factories import (
    bearer, make_community, make_instance, make_post, make_post_reply,
    make_post_reply_bookmark, make_site, make_user, web_ctx,
)


def _clear_votes_cast(user_id):
    """Delete today's vote count for `user_id`, which would otherwise count against another test's user with the same
    id.

    The import is inside because `app.redis_client` is None until `create_app` has run.
    """
    from app import redis_client
    redis_client.delete(f'votes_cast_{date.today()}_{user_id}')


def _seed_reply(*, private=True, community_name='replies'):
    """A user and their reply in a private community, which keeps the eager federation tasks from sending anything.

    The reply has no `path` and there is no Site row; a test that needs either makes it.
    """
    instance = make_instance('local.example', software='piefed')
    user = make_user(instance, 'reader', local=True)
    community = make_community(community_name)
    community.private = private
    db.session.commit()
    post = make_post(community, user, 'https://local.example/p/1')
    reply = make_post_reply(post, user)
    return SimpleNamespace(instance=instance, user=user, community=community,
                           post=post, reply=reply)


def _seed_distinct_reply_counters(s):
    """Give the counters that delete and restore move different values, so that one copied from another shows. Returns
    them as they were set.
    """
    s.post.reply_count = 31
    s.post.reply_count_cross_posted = 17
    s.community.post_reply_count = 8
    s.user.post_reply_count = 3
    db.session.commit()
    return (s.post.reply_count, s.post.reply_count_cross_posted,
            s.community.post_reply_count, s.user.post_reply_count)


def test_extra_rate_limit_check_returns_false_for_any_user(db_session):
    s = _seed_reply()
    assert extra_rate_limit_check(s.user) is False


def test_bookmarking_an_already_bookmarked_reply_raises_through_the_api(db_session):
    s = _seed_reply()
    make_post_reply_bookmark(s.user, s.reply)

    with pytest.raises(Exception, match='already been bookmarked'):
        bookmark_reply(s.reply.id, SRC_API, auth=bearer(s.user))

    assert PostReplyBookmark.query.filter_by(post_reply_id=s.reply.id).count() == 1


def test_bookmarking_an_already_bookmarked_reply_flashes_on_the_web(db_session, app):
    s = _seed_reply()
    make_post_reply_bookmark(s.user, s.reply)

    with web_ctx(app, s.user):
        assert bookmark_reply(s.reply.id, SRC_WEB) is None
        flashed = get_flashed_messages()

    assert len(flashed) == 1
    assert 'already been bookmarked' in flashed[0]
    assert PostReplyBookmark.query.filter_by(post_reply_id=s.reply.id).count() == 1


def test_removing_a_bookmark_that_does_not_exist_flashes_on_the_web(db_session, app):
    s = _seed_reply()
    assert PostReplyBookmark.query.count() == 0

    with web_ctx(app, s.user):
        assert remove_bookmark_reply(s.reply.id, SRC_WEB) is None
        flashed = get_flashed_messages()

    assert len(flashed) == 1
    assert 'was not bookmarked' in flashed[0]
    assert PostReplyBookmark.query.count() == 0


class TestSubscribeReply:
    """The web arm works out `subscribe` from what is stored, so it is a toggle and never meets a missing or duplicate
    subscription. Only another source can reach the two messages for those.
    """

    def test_the_web_arm_ignores_the_subscribe_argument_it_was_given(self, db_session, app):
        make_site()
        s = _seed_reply()
        assert NotificationSubscription.query.count() == 0

        with web_ctx(app, s.user):
            result = subscribe_reply(s.reply.id, False, SRC_WEB)
            body = result.get_data(as_text=True)

        assert NotificationSubscription.query.filter_by(
            entity_id=s.reply.id, user_id=s.user.id).count() == 1
        assert 'fe-no-bell' not in body
        assert 'fe-bell' in body

    def test_the_web_arm_deletes_an_existing_subscription_it_was_told_to_create(self, db_session, app):
        make_site()
        s = _seed_reply()
        subscribe_reply(s.reply.id, True, SRC_API, auth=bearer(s.user))
        assert NotificationSubscription.query.filter_by(entity_id=s.reply.id).count() == 1

        with web_ctx(app, s.user):
            result = subscribe_reply(s.reply.id, True, SRC_WEB)
            body = result.get_data(as_text=True)

        assert NotificationSubscription.query.filter_by(entity_id=s.reply.id).count() == 0
        assert 'fe-no-bell' in body

    def test_unsubscribing_when_none_exists_raises_through_the_api(self, db_session):
        s = _seed_reply()
        assert NotificationSubscription.query.count() == 0

        with pytest.raises(Exception, match='did not exist'):
            subscribe_reply(s.reply.id, False, SRC_API, auth=bearer(s.user))

    def test_subscribing_twice_raises_through_the_api(self, db_session):
        """The row count shows the second call was refused and did not add a duplicate."""
        s = _seed_reply()
        assert subscribe_reply(s.reply.id, True, SRC_API, auth=bearer(s.user)) == s.user.id

        with pytest.raises(Exception, match='already existed'):
            subscribe_reply(s.reply.id, True, SRC_API, auth=bearer(s.user))

        assert NotificationSubscription.query.filter_by(entity_id=s.reply.id).count() == 1

    def test_a_third_source_reaches_the_flash_branches_the_web_arm_cannot(self, db_session, app):
        """No route calls it with SRC_PLD; it is the only way to a source that takes the argument as given and flashes.
        """
        make_site()
        s = _seed_reply()

        with web_ctx(app, s.user):
            result = subscribe_reply(s.reply.id, False, SRC_PLD)
            flashed = get_flashed_messages()

        assert result.status_code == 200
        assert len(flashed) == 1
        assert 'did not exist' in flashed[0]
        assert NotificationSubscription.query.filter_by(
            entity_id=s.reply.id, user_id=s.user.id).count() == 0

        subscribe_reply(s.reply.id, True, SRC_API, auth=bearer(s.user))

        with web_ctx(app, s.user):
            result = subscribe_reply(s.reply.id, True, SRC_PLD)
            flashed = get_flashed_messages()

        assert result.status_code == 200
        assert len(flashed) == 1
        assert 'already existed' in flashed[0]
        assert NotificationSubscription.query.filter_by(
            entity_id=s.reply.id, user_id=s.user.id).count() == 1


class TestVoteForReplySourceAndPermission:
    """Which votes `vote_for_reply` refuses for lack of permission, on both arms.

    A refused vote gives the caller the same return value as an accepted one, so these tests look at the stored votes.
    """

    def test_an_api_upvote_from_a_bot_returns_early_without_voting(self, db_session):
        """`can_upvote` refuses a bot. The return value is the same either way, so the missing vote is the evidence."""
        s = _seed_reply()
        s.user.bot = True
        db.session.commit()

        assert vote_for_reply(s.reply.id, 'upvote', True, None, SRC_API,
                              auth=bearer(s.user)) == s.user.id

        db.session.refresh(s.reply)
        assert s.reply.up_votes == 0
        assert PostReplyVote.query.filter_by(
            post_reply_id=s.reply.id, user_id=s.user.id).count() == 0

    def test_an_api_downvote_returns_early_when_downvotes_are_disabled(self, db_session):
        """Turning downvotes off refuses only this direction. A bot voter would be refused by either check, and would
        not show which one ran.
        """
        site = make_site()
        site.enable_downvotes = False
        db.session.commit()
        s = _seed_reply()

        assert vote_for_reply(s.reply.id, 'downvote', True, None, SRC_API,
                              auth=bearer(s.user)) == s.user.id

        db.session.refresh(s.reply)
        assert s.reply.down_votes == 0
        assert PostReplyVote.query.filter_by(
            post_reply_id=s.reply.id, user_id=s.user.id).count() == 0

    def test_an_api_downvote_lands_when_downvotes_are_enabled(self, db_session):
        """The control for the test above."""
        make_site()
        s = _seed_reply()
        try:
            assert vote_for_reply(s.reply.id, 'downvote', True, None, SRC_API,
                                  auth=bearer(s.user)) == s.user.id

            db.session.refresh(s.reply)
            assert s.reply.down_votes == 1
            assert PostReplyVote.query.filter_by(
                post_reply_id=s.reply.id, user_id=s.user.id).count() == 1
        finally:
            _clear_votes_cast(s.user.id)

    def test_a_permitted_api_voter_passes_both_gates(self, db_session):
        """The control for the bot test: the same call from a user who may vote."""
        s = _seed_reply()
        try:
            assert vote_for_reply(s.reply.id, 'upvote', True, None, SRC_API,
                                  auth=bearer(s.user)) == s.user.id

            db.session.refresh(s.reply)
            assert s.reply.up_votes == 1
            assert PostReplyVote.query.filter_by(
                post_reply_id=s.reply.id, user_id=s.user.id).count() == 1
        finally:
            _clear_votes_cast(s.user.id)

    def test_an_api_vote_lands_on_the_named_reply_as_the_bearers_user(self, db_session):
        """The voter is not the reply's author and there is a second reply, so a vote by the wrong user or on the wrong
        reply shows.
        """
        s = _seed_reply()
        voter = make_user(s.instance, 'voter', local=True)
        decoy = make_post_reply(s.post, s.user, body='decoy')
        db.session.commit()
        try:
            assert vote_for_reply(decoy.id, 'upvote', True, None, SRC_API,
                                  auth=bearer(voter)) == voter.id

            db.session.refresh(s.reply)
            db.session.refresh(decoy)
            assert decoy.up_votes == 1
            assert s.reply.up_votes == 0
            assert PostReplyVote.query.filter_by(
                post_reply_id=decoy.id, user_id=voter.id).count() == 1
            assert PostReplyVote.query.count() == 1
        finally:
            _clear_votes_cast(voter.id)

    def test_a_reversal_is_refused_when_the_permission_that_cast_the_vote_is_gone(self, db_session):
        """A reversal needs the permission that cast the vote. The vote that survives is the evidence, since the return
        value is the same either way.
        """
        s = _seed_reply()
        try:
            vote_for_reply(s.reply.id, 'upvote', True, None, SRC_API,
                           auth=bearer(s.user))
            db.session.refresh(s.reply)
            assert s.reply.up_votes == 1

            s.user.bot = True
            db.session.commit()

            assert vote_for_reply(s.reply.id, 'reversal', True, None, SRC_API,
                                  auth=bearer(s.user)) == s.user.id

            db.session.refresh(s.reply)
            assert s.reply.up_votes == 1
            assert PostReplyVote.query.filter_by(
                post_reply_id=s.reply.id, user_id=s.user.id).count() == 1
        finally:
            _clear_votes_cast(s.user.id)

    def test_a_downvote_reversal_is_refused_when_downvotes_are_disabled(self, db_session):
        """Turning downvotes off affects `can_downvote` only, so this shows that a downvote's reversal asks that and not
        `can_upvote`.
        """
        site = make_site()
        s = _seed_reply()
        try:
            vote_for_reply(s.reply.id, 'downvote', True, None, SRC_API,
                           auth=bearer(s.user))
            db.session.refresh(s.reply)
            assert s.reply.down_votes == 1

            site.enable_downvotes = False
            db.session.commit()

            assert vote_for_reply(s.reply.id, 'reversal', True, None, SRC_API,
                                  auth=bearer(s.user)) == s.user.id

            db.session.refresh(s.reply)
            assert s.reply.down_votes == 1
            assert PostReplyVote.query.filter_by(
                post_reply_id=s.reply.id, user_id=s.user.id).count() == 1
        finally:
            _clear_votes_cast(s.user.id)

    def test_a_downvote_reversal_lands_when_downvotes_are_enabled(self, db_session):
        """The control for the test above."""
        make_site()
        s = _seed_reply()
        try:
            vote_for_reply(s.reply.id, 'downvote', True, None, SRC_API,
                           auth=bearer(s.user))
            db.session.refresh(s.reply)
            assert s.reply.down_votes == 1

            assert vote_for_reply(s.reply.id, 'reversal', True, None, SRC_API,
                                  auth=bearer(s.user)) == s.user.id

            db.session.refresh(s.reply)
            assert s.reply.down_votes == 0
            assert PostReplyVote.query.filter_by(
                post_reply_id=s.reply.id, user_id=s.user.id).count() == 0
        finally:
            _clear_votes_cast(s.user.id)

    def test_a_reversal_with_no_existing_vote_is_not_refused_by_the_gate(self, db_session):
        s = _seed_reply()
        try:
            assert vote_for_reply(s.reply.id, 'reversal', True, None, SRC_API,
                                  auth=bearer(s.user)) == s.user.id

            assert PostReplyVote.query.filter_by(
                post_reply_id=s.reply.id, user_id=s.user.id).count() == 0
        finally:
            _clear_votes_cast(s.user.id)

    def test_a_permitted_voter_can_still_reverse_their_own_vote(self, db_session):
        """The control for the refused reversals."""
        s = _seed_reply()
        try:
            vote_for_reply(s.reply.id, 'upvote', True, None, SRC_API,
                           auth=bearer(s.user))
            db.session.refresh(s.reply)
            assert s.reply.up_votes == 1

            assert vote_for_reply(s.reply.id, 'reversal', True, None, SRC_API,
                                  auth=bearer(s.user)) == s.user.id

            db.session.refresh(s.reply)
            assert s.reply.up_votes == 0
            assert PostReplyVote.query.filter_by(
                post_reply_id=s.reply.id, user_id=s.user.id).count() == 0
        finally:
            _clear_votes_cast(s.user.id)

    def test_a_web_reversal_is_refused_when_the_permission_that_cast_the_vote_is_gone(
            self, db_session, app):
        """The web arm answers a refusal with the buttons, unchanged, and not with an error."""
        make_site()
        s = _seed_reply()
        try:
            vote_for_reply(s.reply.id, 'upvote', True, None, SRC_API,
                           auth=bearer(s.user))
            s.user.bot = True
            db.session.commit()

            with web_ctx(app, s.user):
                result = vote_for_reply(s.reply.id, 'reversal', True, None, SRC_WEB)

            assert result.status_code == 200
            assert PostReplyVote.query.filter_by(
                post_reply_id=s.reply.id, user_id=s.user.id).count() == 1
        finally:
            _clear_votes_cast(s.user.id)

    def test_a_web_reversal_still_works_for_a_permitted_voter(self, db_session, app):
        """The control for the test above."""
        make_site()
        s = _seed_reply()
        try:
            vote_for_reply(s.reply.id, 'upvote', True, None, SRC_API,
                           auth=bearer(s.user))

            with web_ctx(app, s.user):
                vote_for_reply(s.reply.id, 'reversal', True, None, SRC_WEB)

            assert PostReplyVote.query.filter_by(
                post_reply_id=s.reply.id, user_id=s.user.id).count() == 0
        finally:
            _clear_votes_cast(s.user.id)

    def test_the_web_arm_loads_the_reply_and_reads_current_user(self, db_session, app):
        """The voter is not the reply's author and there is a second reply, so the wrong user or the wrong reply shows.
        """
        make_site()
        s = _seed_reply()
        voter = make_user(s.instance, 'voter', local=True)
        decoy = make_post_reply(s.post, s.user, body='decoy')
        db.session.commit()
        try:
            with web_ctx(app, voter):
                result = vote_for_reply(decoy.id, 'upvote', True, None, SRC_WEB)
                body = result.get_data(as_text=True)

            db.session.refresh(s.reply)
            db.session.refresh(decoy)
            assert decoy.up_votes == 1
            assert s.reply.up_votes == 0
            assert PostReplyVote.query.filter_by(
                post_reply_id=decoy.id, user_id=voter.id).count() == 1
            assert PostReplyVote.query.count() == 1
            assert 'redirect_login' not in body
            assert 'voted_up' in body
            assert 'fe-arrow-up-circle' in body
        finally:
            _clear_votes_cast(voter.id)


class TestVoteForReplyGuardsAndReturns:
    """The ban and the daily quota, and which button the web arm's response marks as pressed."""

    def test_a_banned_user_is_refused_with_403(self, db_session, app):
        """Through the web arm, because the API refuses a banned user's token before this check. The type matters: a
        plain exception would be a 500.
        """
        s = _seed_reply()
        s.user.banned = True
        db.session.commit()

        with web_ctx(app, s.user):
            with pytest.raises(HTTPException) as exc:
                vote_for_reply(s.reply.id, 'upvote', True, None, SRC_WEB)

        assert exc.value.code == 403

        db.session.refresh(s.reply)
        assert s.reply.up_votes == 0
        assert PostReplyVote.query.filter_by(
            post_reply_id=s.reply.id, user_id=s.user.id).count() == 0

    def test_a_user_over_the_vote_quota_is_refused_with_429(self, db_session, app, monkeypatch):
        """A quota of -1 refuses the first vote, so no vote has to be cast, or cleared from redis, to get there."""
        s = _seed_reply()
        monkeypatch.setitem(app.config, 'VOTE_QUOTA', -1)

        with pytest.raises(HTTPException) as exc:
            vote_for_reply(s.reply.id, 'upvote', True, None, SRC_API, auth=bearer(s.user))

        assert exc.value.code == 429

        db.session.refresh(s.reply)
        assert s.reply.up_votes == 0
        assert PostReplyVote.query.filter_by(
            post_reply_id=s.reply.id, user_id=s.user.id).count() == 0

    def test_a_web_downvote_takes_the_elif_and_marks_recently_downvoted(self, db_session, app):
        make_site()
        s = _seed_reply()
        try:
            with web_ctx(app, s.user):
                result = vote_for_reply(s.reply.id, 'downvote', True, None, SRC_WEB)
                body = result.get_data(as_text=True)

            db.session.refresh(s.reply)
            assert s.reply.down_votes == 1
            assert PostReplyVote.query.filter_by(
                post_reply_id=s.reply.id, user_id=s.user.id).count() == 1
            assert 'redirect_login' not in body
            assert 'voted_down' in body
            assert 'fe-arrow-down-circle' in body
            assert 'voted_up' not in body
        finally:
            _clear_votes_cast(s.user.id)

    def test_a_web_vote_that_undoes_an_existing_one_marks_neither(self, db_session, app):
        make_site()
        s = _seed_reply()
        try:
            with web_ctx(app, s.user):
                vote_for_reply(s.reply.id, 'upvote', True, None, SRC_WEB)
                result = vote_for_reply(s.reply.id, 'upvote', True, None, SRC_WEB)
                body = result.get_data(as_text=True)

            db.session.refresh(s.reply)
            assert s.reply.up_votes == 0
            assert PostReplyVote.query.filter_by(
                post_reply_id=s.reply.id, user_id=s.user.id).count() == 0
            assert 'redirect_login' not in body
            assert 'upvote_button' in body
            assert 'voted_up' not in body
            assert 'voted_down' not in body
        finally:
            _clear_votes_cast(s.user.id)

    def test_a_web_downvote_that_undoes_an_existing_one_marks_neither(self, db_session, app):
        make_site()
        s = _seed_reply()
        try:
            with web_ctx(app, s.user):
                vote_for_reply(s.reply.id, 'downvote', True, None, SRC_WEB)
                result = vote_for_reply(s.reply.id, 'downvote', True, None, SRC_WEB)
                body = result.get_data(as_text=True)

            db.session.refresh(s.reply)
            assert s.reply.down_votes == 0
            assert PostReplyVote.query.filter_by(
                post_reply_id=s.reply.id, user_id=s.user.id).count() == 0
            assert 'redirect_login' not in body
            assert 'upvote_button' in body
            assert 'voted_down' not in body
            assert 'voted_up' not in body
        finally:
            _clear_votes_cast(s.user.id)

    def test_a_web_reversal_that_only_rewrites_the_emoji_marks_neither(self, db_session, app):
        """Reversing with a new emoji keeps the upvote and changes its emoji. The direction is still 'reversal', so
        neither button is marked.
        """
        make_site()
        s = _seed_reply()
        try:
            with web_ctx(app, s.user):
                vote_for_reply(s.reply.id, 'upvote', True, None, SRC_WEB)
                result = vote_for_reply(s.reply.id, 'reversal', True, '👍', SRC_WEB)
                body = result.get_data(as_text=True)

            db.session.refresh(s.reply)
            assert s.reply.up_votes == 1
            vote = PostReplyVote.query.filter_by(
                post_reply_id=s.reply.id, user_id=s.user.id).one()
            assert vote.emoji == '👍'
            assert 'redirect_login' not in body
            assert 'upvote_button' in body
            assert 'voted_down' not in body
            assert 'voted_up' not in body
        finally:
            _clear_votes_cast(s.user.id)

    def test_a_voter_exactly_at_the_vote_quota_is_refused(self, db_session, app, monkeypatch):
        """The quota is the number of votes allowed, so a voter who has used all of it is refused."""
        s = _seed_reply()
        monkeypatch.setitem(app.config, 'VOTE_QUOTA', 0)

        with pytest.raises(HTTPException) as exc:
            vote_for_reply(s.reply.id, 'upvote', True, None, SRC_API, auth=bearer(s.user))

        assert exc.value.code == 429
        db.session.refresh(s.reply)
        assert s.reply.up_votes == 0

class TestDeleteReply:
    """A reply's author deleting it: the counters it moves, and who is refused."""

    def test_an_api_delete_decrements_all_four_counters(self, db_session):
        s = _seed_reply()
        before = _seed_distinct_reply_counters(s)

        user_id, reply = delete_reply(s.reply.id, SRC_API, auth=bearer(s.user))

        assert (user_id, reply.id) == (s.user.id, s.reply.id)
        db.session.refresh(s.post)
        db.session.refresh(s.community)
        db.session.refresh(s.user)
        assert (s.post.reply_count, s.post.reply_count_cross_posted,
                s.community.post_reply_count, s.user.post_reply_count) == \
               (before[0] - 1, before[1] - 1, before[2] - 1, before[3] - 1)

    def test_a_web_delete_reads_current_user_and_returns_none(self, db_session, app):
        s = _seed_reply()
        before = _seed_distinct_reply_counters(s)[3]

        with web_ctx(app, s.user):
            assert delete_reply(s.reply.id, SRC_WEB, auth=None) is None

        db.session.refresh(s.reply)
        db.session.refresh(s.user)
        assert s.reply.deleted_by == s.user.id
        assert s.user.post_reply_count == before - 1

    def test_a_bot_authors_reply_skips_the_three_post_and_community_counters(self, db_session):
        """A bot's replies never counted towards the post or the community, so deleting one must not lower those. The
        bot's own count still drops.
        """
        s = _seed_reply()
        s.user.bot = True
        before = _seed_distinct_reply_counters(s)

        delete_reply(s.reply.id, SRC_API, auth=bearer(s.user))

        db.session.refresh(s.post)
        db.session.refresh(s.community)
        db.session.refresh(s.user)
        assert (s.post.reply_count, s.post.reply_count_cross_posted,
                s.community.post_reply_count) == before[:3]
        assert s.user.post_reply_count == before[3] - 1

    def test_a_reply_with_ancestors_decrements_their_child_counts(self, db_session):
        """The count drops on every ancestor in `path`, and not on the reply itself or on one outside the thread. The
        update is raw SQL, so the rows are refreshed before they are read.
        """
        s = _seed_reply()
        parent = make_post_reply(s.post, s.user, body='parent')
        bystander = make_post_reply(s.post, s.user, body='bystander')
        parent.child_count = 1
        bystander.child_count = 1
        s.reply.child_count = 6
        s.reply.path = [0, parent.id, s.reply.id]
        db.session.commit()

        delete_reply(s.reply.id, SRC_API, auth=bearer(s.user))

        db.session.refresh(parent)
        db.session.refresh(bystander)
        db.session.refresh(s.reply)
        assert parent.child_count == 0
        assert bystander.child_count == 1
        assert s.reply.child_count == 6

    @pytest.mark.parametrize('cross_posted', [0, None])
    def test_a_delete_leaves_a_zero_or_null_cross_posted_count_alone(self, db_session, cross_posted):
        """A zero must not go negative, and a NULL must not raise."""
        s = _seed_reply()
        s.reply.post.reply_count_cross_posted = cross_posted
        db.session.commit()

        delete_reply(s.reply.id, SRC_API, auth=bearer(s.user))

        db.session.refresh(s.reply.post)
        assert s.reply.post.reply_count_cross_posted == cross_posted
        assert s.reply.deleted is True

    def test_a_non_author_cannot_delete_another_users_reply(self, db_session):
        s = _seed_reply()
        interloper = make_user(s.instance, 'interloper', local=True)
        db.session.commit()

        with pytest.raises(Exception, match='incorrect_login'):
            delete_reply(s.reply.id, SRC_API, auth=bearer(interloper))

        db.session.refresh(s.reply)
        assert s.reply.deleted is False
        assert s.reply.deleted_by is None

    def test_a_non_author_web_delete_is_a_403(self, db_session, app):
        s = _seed_reply()
        interloper = make_user(s.instance, 'interloper', local=True)
        db.session.commit()

        with web_ctx(app, interloper):
            with pytest.raises(HTTPException) as exc:
                delete_reply(s.reply.id, SRC_WEB, None)

        assert exc.value.code == 403
        db.session.refresh(s.reply)
        assert s.reply.deleted is False

    def test_deleting_a_missing_reply_is_a_404(self, db_session):
        s = _seed_reply()

        with pytest.raises(HTTPException) as exc:
            delete_reply(s.reply.id + 1000, SRC_API, auth=bearer(s.user))

        assert exc.value.code == 404

    def test_deleting_an_already_deleted_reply_is_a_no_op(self, db_session):
        s = _seed_reply()
        delete_reply(s.reply.id, SRC_API, auth=bearer(s.user))
        db.session.refresh(s.reply.author)
        before = s.reply.author.post_reply_count

        user_id, reply = delete_reply(s.reply.id, SRC_API, auth=bearer(s.user))

        assert (user_id, reply.id) == (s.user.id, s.reply.id)
        db.session.refresh(s.reply.author)
        assert s.reply.author.post_reply_count == before

    def test_deleting_a_one_element_path_reply_does_not_reach_the_empty_in_operand(self, db_session):
        """Such a path has no ancestors, and an empty `IN ()` is a SQL error."""
        s = _seed_reply()
        parent = make_post_reply(s.post, s.user)
        db.session.commit()
        parent.child_count = 5
        s.reply.path = [parent.id]
        db.session.commit()

        delete_reply(s.reply.id, SRC_API, auth=bearer(s.user))

        db.session.refresh(s.reply)
        db.session.refresh(parent)
        assert s.reply.deleted is True
        assert s.reply.deleted_by == s.user.id
        assert parent.child_count == 5


class TestRestoreReply:
    """A reply's author restoring it: the counters it moves, and who is refused."""

    def _deleted(self, *, bot=False):
        """A reply that its author has deleted through `delete_reply`, optionally a bot's."""
        s = _seed_reply()
        if bot:
            s.user.bot = True
        _seed_distinct_reply_counters(s)
        delete_reply(s.reply.id, SRC_API, auth=bearer(s.user))
        return s

    def test_an_api_restore_returns_the_user_and_the_reply(self, db_session):
        s = self._deleted()
        before = (s.post.reply_count, s.user.post_reply_count)
        assert s.reply.deleted_by == s.user.id

        user_id, reply = restore_reply(s.reply.id, SRC_API, auth=bearer(s.user))

        assert (user_id, reply.id) == (s.user.id, s.reply.id)
        db.session.refresh(s.post)
        db.session.refresh(s.user)
        db.session.refresh(s.reply)
        assert (s.post.reply_count, s.user.post_reply_count) == (before[0] + 1, before[1] + 1)
        assert s.reply.deleted_by is None

    def test_a_web_restore_flashes_and_returns_none(self, db_session, app):
        s = self._deleted()
        before = s.user.post_reply_count

        with web_ctx(app, s.user):
            assert restore_reply(s.reply.id, SRC_WEB, auth=None) is None
            flashed = get_flashed_messages()

        assert len(flashed) == 1
        assert 'restored' in flashed[0]
        db.session.refresh(s.reply)
        db.session.refresh(s.user)
        assert s.reply.deleted is False
        assert s.user.post_reply_count == before + 1

    def test_a_bot_authors_reply_skips_the_post_counter_on_restore(self, db_session):
        """Restoring a bot's reply raises only the bot's own count. The baseline is taken after the delete."""
        s = self._deleted(bot=True)
        before = (s.post.reply_count, s.post.reply_count_cross_posted,
                  s.community.post_reply_count, s.user.post_reply_count)

        restore_reply(s.reply.id, SRC_API, auth=bearer(s.user))

        db.session.refresh(s.post)
        db.session.refresh(s.community)
        db.session.refresh(s.user)
        assert (s.post.reply_count, s.post.reply_count_cross_posted,
                s.community.post_reply_count, s.user.post_reply_count) == \
            (before[0], before[1], before[2], before[3] + 1)

    def test_a_reply_with_ancestors_restores_their_child_counts(self, db_session):
        """The reply is marked deleted through the ORM, so only the restore can move `child_count`."""
        s = _seed_reply()
        parent = make_post_reply(s.post, s.user, body='parent')
        bystander = make_post_reply(s.post, s.user, body='bystander')
        parent.child_count = 4
        bystander.child_count = 9
        s.reply.child_count = 6
        s.reply.path = [0, parent.id, s.reply.id]
        s.reply.deleted = True
        s.reply.deleted_by = s.user.id  # the author's own delete; restore_reply refuses any other
        db.session.commit()

        restore_reply(s.reply.id, SRC_API, auth=bearer(s.user))

        db.session.refresh(parent)
        db.session.refresh(bystander)
        db.session.refresh(s.reply)
        assert parent.child_count == 5
        assert bystander.child_count == 9
        assert s.reply.child_count == 6

    def test_a_delete_restore_cycle_returns_all_three_counters_to_level(self, db_session):
        """Counters that did not return to level would drift with every cycle."""
        s = _seed_reply()
        before = _seed_distinct_reply_counters(s)

        delete_reply(s.reply.id, SRC_API, auth=bearer(s.user))
        restore_reply(s.reply.id, SRC_API, auth=bearer(s.user))

        db.session.refresh(s.post)
        db.session.refresh(s.community)
        assert s.post.reply_count == before[0]
        assert s.post.reply_count_cross_posted == before[1]
        assert s.community.post_reply_count == before[2]

    def test_a_non_author_cannot_restore_another_users_reply(self, db_session):
        s = self._deleted()
        interloper = make_user(s.instance, 'interloper', local=True)
        db.session.commit()

        with pytest.raises(Exception, match='incorrect_login'):
            restore_reply(s.reply.id, SRC_API, auth=bearer(interloper))

        db.session.refresh(s.reply)
        assert s.reply.deleted is True
        assert s.reply.deleted_by == s.user.id

    def test_the_author_cannot_undo_a_moderators_removal(self, db_session, app):
        s = self._deleted()
        moderator = make_user(s.instance, 'remover', local=True)
        s.reply.deleted_by = moderator.id
        db.session.commit()

        with pytest.raises(Exception, match='Does not have permission'):
            restore_reply(s.reply.id, SRC_API, auth=bearer(s.user))
        with web_ctx(app, s.user):
            with pytest.raises(HTTPException) as exc:
                restore_reply(s.reply.id, SRC_WEB, auth=None)

        assert exc.value.code == 403
        db.session.refresh(s.reply)
        assert s.reply.deleted is True
        assert s.reply.deleted_by == moderator.id

    def test_restoring_a_missing_reply_is_a_404(self, db_session):
        s = self._deleted()

        with pytest.raises(HTTPException) as exc:
            restore_reply(s.reply.id + 1000, SRC_API, auth=bearer(s.user))

        assert exc.value.code == 404

    def test_restoring_a_live_reply_is_a_no_op(self, db_session):
        s = _seed_reply()
        db.session.refresh(s.reply.author)
        before = s.reply.author.post_reply_count

        restore_reply(s.reply.id, SRC_API, auth=bearer(s.user))

        db.session.refresh(s.reply.author)
        assert s.reply.author.post_reply_count == before

    def test_restoring_a_one_element_path_reply_does_not_reach_the_empty_in_operand(self, db_session):
        """Such a path has no ancestors, and an empty `IN ()` is a SQL error. The reply is marked deleted through the
        ORM, so the test doesn't depend on `delete_reply` handling the same path.
        """
        s = _seed_reply()
        parent = make_post_reply(s.post, s.user)
        db.session.commit()
        parent.child_count = 5
        s.reply.path = [parent.id]
        s.reply.deleted = True
        s.reply.deleted_by = s.user.id
        db.session.commit()

        restore_reply(s.reply.id, SRC_API, auth=bearer(s.user))

        db.session.refresh(s.reply)
        db.session.refresh(parent)
        assert s.reply.deleted is False
        assert s.reply.deleted_by is None
        assert parent.child_count == 5


def test_bookmarking_a_reply_that_does_not_resolve_raises_no_result_found(db_session):
    """The web routes turn `NoResultFound` into a 404."""
    from sqlalchemy.orm.exc import NoResultFound
    s = _seed_reply()

    with pytest.raises(NoResultFound):
        bookmark_reply(s.reply.id + 1000, SRC_API, auth=bearer(s.user))

    assert PostReplyBookmark.query.count() == 0


def test_removing_a_bookmark_of_a_reply_that_does_not_resolve_raises_no_result_found(db_session):
    """The web routes turn `NoResultFound` into a 404."""
    from sqlalchemy.orm.exc import NoResultFound
    s = _seed_reply()
    make_post_reply_bookmark(s.user, s.reply)

    with pytest.raises(NoResultFound):
        remove_bookmark_reply(s.reply.id + 1000, SRC_API, auth=bearer(s.user))

    assert PostReplyBookmark.query.filter_by(post_reply_id=s.reply.id).count() == 1


def test_a_web_reversal_with_no_existing_vote_is_not_refused_and_records_nothing(db_session, app):
    make_site()
    s = _seed_reply()
    try:
        with web_ctx(app, s.user):
            result = vote_for_reply(s.reply.id, 'reversal', True, None, SRC_WEB)

        assert result.status_code == 200
        assert PostReplyVote.query.filter_by(
            post_reply_id=s.reply.id, user_id=s.user.id).count() == 0
    finally:
        _clear_votes_cast(s.user.id)


def test_a_web_user_cannot_restore_another_users_reply(db_session, app):
    s = _seed_reply()
    delete_reply(s.reply.id, SRC_API, auth=bearer(s.user))
    interloper = make_user(s.reply.author.instance, 'web-interloper', local=True)
    db.session.commit()

    with web_ctx(app, interloper):
        with pytest.raises(HTTPException) as exc:
            restore_reply(s.reply.id, SRC_WEB, auth=None)

    assert exc.value.code == 403
    db.session.refresh(s.reply)
    assert s.reply.deleted is True
