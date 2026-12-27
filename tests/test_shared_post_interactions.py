"""What a reader does to a post, in app/shared/post.py: voting on a post or in its poll, bookmarking, subscribing,
marking read, and reading its flair list.

The API branch takes a bearer token and needs no request context; the web branch reads `current_user`, so its tests
run inside `web_ctx`. A rendered web answer is a Flask `Response`, never a string. `seed_post_context` makes the
community private, which stops the federation tasks before they send anything. `local_only` would not do for that,
because `can_downvote` also reads it.

The Redis here is the real one, shared by the whole run, while user ids start again after every test. So a test that
casts a vote, or sets the day's vote count, must end with `_clear_votes_cast`.
"""

import pytest
from datetime import date

from flask import get_flashed_messages

from app import db
from app.constants import SRC_API, SRC_PLD, SRC_WEB
from app.models import CommunityBan, Poll, PollChoice, PollChoiceVote, PostBookmark, \
    NotificationSubscription, PostVote, read_posts
from app.shared.post import (
    bookmark_post,
    extra_rate_limit_check,
    get_post_flair_list,
    mark_post_read,
    remove_bookmark_post,
    subscribe_post,
    vote_for_poll,
    vote_for_post,
)
from tests.factories import a_keypair, bearer, make_community, make_instance, make_post, \
    make_post_flair, make_site, make_user, seed_post_context, web_ctx


def _clear_votes_cast(user_id):
    """Delete the user's vote count for today. The import is inside the function because `app.redis_client` is None
    until `create_app` has run.
    """
    from app import redis_client
    redis_client.delete(f'votes_cast_{date.today()}_{user_id}')


def test_extra_rate_limit_check_returns_false_for_any_user(db_session):
    s = seed_post_context()

    assert extra_rate_limit_check(s.voter) is False


def test_flair_list_loads_the_post_when_given_an_integer(db_session):
    s = seed_post_context()
    make_post_flair(s.post, name='news')

    flair_list = get_post_flair_list(s.post.id)

    assert {f.id for f in flair_list} == {f.id for f in s.post.flair}
    assert len(flair_list) == 1


def test_flair_list_accepts_a_post_object_and_skips_the_lookup(db_session):
    s = seed_post_context()
    make_post_flair(s.post, name='news')

    flair_list = get_post_flair_list(s.post)

    assert len(flair_list) == 1


def test_flair_list_returns_an_empty_list_when_the_post_has_no_flair(db_session):
    s = seed_post_context()

    flair_list = get_post_flair_list(s.post)

    assert flair_list == []


def test_marking_read_inserts_one_row_per_post_id(db_session):
    s = seed_post_context()
    second = make_post(s.community, s.author, 'https://local.example/p/2')

    mark_post_read([s.post.id, second.id], True, s.voter.id)

    rows = db.session.execute(
        read_posts.select().where(read_posts.c.user_id == s.voter.id)).fetchall()
    assert {row.read_post_id for row in rows} == {s.post.id, second.id}


def test_marking_read_twice_updates_rather_than_duplicating(db_session):
    s = seed_post_context()

    mark_post_read([s.post.id], True, s.voter.id)
    first = db.session.execute(
        read_posts.select().where(read_posts.c.user_id == s.voter.id)).fetchone()
    mark_post_read([s.post.id], True, s.voter.id)

    rows = db.session.execute(
        read_posts.select().where(read_posts.c.user_id == s.voter.id)).fetchall()
    assert len(rows) == 1
    assert rows[0].interacted_at >= first.interacted_at


def test_marking_unread_deletes_the_row(db_session):
    s = seed_post_context()
    mark_post_read([s.post.id], True, s.voter.id)

    mark_post_read([s.post.id], False, s.voter.id)

    rows = db.session.execute(
        read_posts.select().where(read_posts.c.user_id == s.voter.id)).fetchall()
    assert rows == []


def test_an_empty_post_id_list_still_bumps_last_seen(db_session):
    """Being active counts even when no post is named, so `last_seen` is updated all the same."""
    s = seed_post_context()
    s.voter.last_seen = None
    db.session.commit()

    mark_post_read([], True, s.voter.id)

    db.session.refresh(s.voter)
    assert s.voter.last_seen is not None
    rows = db.session.execute(
        read_posts.select().where(read_posts.c.user_id == s.voter.id)).fetchall()
    assert rows == []


def test_an_empty_post_id_list_on_the_unread_branch_also_bumps_last_seen(db_session):
    s = seed_post_context()
    s.voter.last_seen = None
    db.session.commit()

    mark_post_read([], False, s.voter.id)

    db.session.refresh(s.voter)
    assert s.voter.last_seen is not None


def test_bookmarking_through_the_api_creates_the_row_and_marks_read(db_session):
    s = seed_post_context()

    result = bookmark_post(s.post.id, SRC_API, auth=bearer(s.voter))

    assert result == s.voter.id
    assert db.session.query(PostBookmark).filter_by(
        post_id=s.post.id, user_id=s.voter.id).count() == 1
    rows = db.session.execute(
        read_posts.select().where(read_posts.c.user_id == s.voter.id)).fetchall()
    assert {row.read_post_id for row in rows} == {s.post.id}


def test_bookmarking_through_the_web_reads_current_user_and_returns_none(db_session, app):
    s = seed_post_context()

    with web_ctx(app, s.voter):
        result = bookmark_post(s.post.id, SRC_WEB)

    assert result is None
    assert db.session.query(PostBookmark).filter_by(
        post_id=s.post.id, user_id=s.voter.id).count() == 1


def test_bookmarking_twice_through_the_api_raises(db_session):
    s = seed_post_context()
    bookmark_post(s.post.id, SRC_API, auth=bearer(s.voter))

    with pytest.raises(Exception, match='already been bookmarked'):
        bookmark_post(s.post.id, SRC_API, auth=bearer(s.voter))

    assert db.session.query(PostBookmark).filter_by(
        post_id=s.post.id, user_id=s.voter.id).count() == 1


def test_bookmarking_twice_through_the_web_flashes_instead_of_raising(db_session, app):
    """The web route has no handler for the exception that the API gets, so the web branch shows a message instead."""
    s = seed_post_context()
    with web_ctx(app, s.voter):
        bookmark_post(s.post.id, SRC_WEB)

    with web_ctx(app, s.voter):
        result = bookmark_post(s.post.id, SRC_WEB)
        flashed = get_flashed_messages()

    assert result is None
    assert len(flashed) == 1
    assert 'already been bookmarked' in flashed[0]
    assert db.session.query(PostBookmark).filter_by(
        post_id=s.post.id, user_id=s.voter.id).count() == 1


def test_removing_a_bookmark_through_the_api_deletes_it(db_session):
    s = seed_post_context()
    bookmark_post(s.post.id, SRC_API, auth=bearer(s.voter))

    result = remove_bookmark_post(s.post.id, SRC_API, auth=bearer(s.voter))

    assert result == s.voter.id
    assert db.session.query(PostBookmark).filter_by(
        post_id=s.post.id, user_id=s.voter.id).count() == 0


def test_removing_a_bookmark_that_does_not_exist_raises_through_the_api(db_session):
    s = seed_post_context()

    with pytest.raises(Exception, match='was not bookmarked'):
        remove_bookmark_post(s.post.id, SRC_API, auth=bearer(s.voter))


def test_removing_a_bookmark_that_does_not_exist_flashes_on_the_web(db_session, app):
    s = seed_post_context()

    with web_ctx(app, s.voter):
        result = remove_bookmark_post(s.post.id, SRC_WEB)
        flashed = get_flashed_messages()

    assert result is None
    assert len(flashed) == 1
    assert 'was not bookmarked' in flashed[0]


def test_subscribing_through_the_api_creates_the_subscription(db_session):
    s = seed_post_context()

    result = subscribe_post(s.post.id, True, SRC_API, auth=bearer(s.voter))

    assert result == s.voter.id
    assert db.session.query(NotificationSubscription).filter_by(
        entity_id=s.post.id, user_id=s.voter.id).count() == 1


def test_subscribing_twice_through_the_api_raises(db_session):
    s = seed_post_context()
    subscribe_post(s.post.id, True, SRC_API, auth=bearer(s.voter))

    with pytest.raises(Exception, match='already existed'):
        subscribe_post(s.post.id, True, SRC_API, auth=bearer(s.voter))

    assert db.session.query(NotificationSubscription).filter_by(
        entity_id=s.post.id, user_id=s.voter.id).count() == 1


def test_unsubscribing_through_the_api_deletes_the_subscription(db_session):
    s = seed_post_context()
    subscribe_post(s.post.id, True, SRC_API, auth=bearer(s.voter))

    result = subscribe_post(s.post.id, False, SRC_API, auth=bearer(s.voter))

    assert result == s.voter.id
    assert db.session.query(NotificationSubscription).filter_by(
        entity_id=s.post.id, user_id=s.voter.id).count() == 0


def test_unsubscribing_when_none_exists_raises_through_the_api(db_session):
    s = seed_post_context()

    with pytest.raises(Exception, match='did not exist'):
        subscribe_post(s.post.id, False, SRC_API, auth=bearer(s.voter))

    assert db.session.query(NotificationSubscription).filter_by(
        entity_id=s.post.id, user_id=s.voter.id).count() == 0


def test_the_web_arm_ignores_the_subscribe_argument_it_was_given(db_session, app):
    """On the web this is a toggle: False is passed here, but there was no subscription, so one is made."""
    s = seed_post_context()
    assert db.session.query(NotificationSubscription).filter_by(
        entity_id=s.post.id, user_id=s.voter.id).count() == 0

    with web_ctx(app, s.voter):
        result = subscribe_post(s.post.id, False, SRC_WEB)

    assert result.status_code == 200
    assert db.session.query(NotificationSubscription).filter_by(
        entity_id=s.post.id, user_id=s.voter.id).count() == 1


def test_the_web_arm_removes_an_existing_subscription_when_toggled(db_session, app):
    s = seed_post_context()
    with web_ctx(app, s.voter):
        subscribe_post(s.post.id, True, SRC_WEB)

    assert db.session.query(NotificationSubscription).filter_by(
        entity_id=s.post.id, user_id=s.voter.id).count() == 1

    with web_ctx(app, s.voter):
        result = subscribe_post(s.post.id, True, SRC_WEB)

    assert result.status_code == 200
    assert db.session.query(NotificationSubscription).filter_by(
        entity_id=s.post.id, user_id=s.voter.id).count() == 0


def test_a_third_source_reaches_the_flash_branches_the_web_arm_cannot(db_session, app):
    """The web toggle and the API's exceptions both leave the two messages unreachable: a third source is needed, and
    SRC_PLD is only that. Nothing in the app calls `subscribe_post` with it.
    """
    s = seed_post_context()

    with web_ctx(app, s.voter):
        result = subscribe_post(s.post.id, False, SRC_PLD)
        flashed = get_flashed_messages()

    assert result.status_code == 200
    assert len(flashed) == 1
    assert 'did not exist' in flashed[0]
    assert db.session.query(NotificationSubscription).filter_by(
        entity_id=s.post.id, user_id=s.voter.id).count() == 0

    subscribe_post(s.post.id, True, SRC_API, auth=bearer(s.voter))

    with web_ctx(app, s.voter):
        result = subscribe_post(s.post.id, True, SRC_PLD)
        flashed = get_flashed_messages()

    assert result.status_code == 200
    assert len(flashed) == 1
    assert 'already existed' in flashed[0]
    assert db.session.query(NotificationSubscription).filter_by(
        entity_id=s.post.id, user_id=s.voter.id).count() == 1


def test_an_api_upvote_from_a_bot_returns_early_without_voting(db_session):
    """A refused vote returns the same user id as an accepted one, so the missing row is what shows the refusal."""
    s = seed_post_context()
    s.voter.bot = True
    db.session.commit()

    result = vote_for_post(s.post.id, 'upvote', True, None, SRC_API,
                            auth=bearer(s.voter))

    assert result == s.voter.id
    assert db.session.query(PostVote).filter_by(
        user_id=s.voter.id, post_id=s.post.id).count() == 0


def test_an_api_downvote_returns_early_when_downvotes_are_disabled(db_session):
    s = seed_post_context()
    s.site.enable_downvotes = False
    db.session.commit()

    result = vote_for_post(s.post.id, 'downvote', True, None, SRC_API,
                            auth=bearer(s.voter))

    assert result == s.voter.id
    assert db.session.query(PostVote).filter_by(
        user_id=s.voter.id, post_id=s.post.id).count() == 0


def test_an_api_upvote_passes_both_gates_and_records_the_vote(db_session):
    s = seed_post_context()

    try:
        result = vote_for_post(s.post.id, 'upvote', True, None, SRC_API,
                                auth=bearer(s.voter))

        assert result == s.voter.id
        assert db.session.query(PostVote).filter_by(
            user_id=s.voter.id, post_id=s.post.id).count() == 1
    finally:
        _clear_votes_cast(s.voter.id)


def test_an_api_reversal_is_refused_when_the_permission_that_cast_the_vote_is_gone(db_session):
    """'reversal' names no permission of its own, so it takes the one that would cast the existing vote: here an
    upvote, by a user who may no longer upvote. A refused reversal returns the same user id as an accepted one, so
    the row that is left is the proof.
    """
    s = seed_post_context()
    try:
        vote_for_post(s.post.id, 'upvote', True, None, SRC_API,
                      auth=bearer(s.voter))
        assert db.session.query(PostVote).filter_by(
            user_id=s.voter.id, post_id=s.post.id).count() == 1

        s.voter.bot = True
        db.session.commit()

        result = vote_for_post(s.post.id, 'reversal', True, None, SRC_API,
                               auth=bearer(s.voter))

        assert result == s.voter.id
        assert db.session.query(PostVote).filter_by(
            user_id=s.voter.id, post_id=s.post.id).count() == 1
    finally:
        _clear_votes_cast(s.voter.id)


def test_an_api_downvote_reversal_is_refused_when_downvotes_are_disabled(db_session):
    """Turning downvotes off refuses `can_downvote` but not `can_upvote`, which shows that the right one is asked. The
    bot flag would refuse both.
    """
    s = seed_post_context()
    try:
        vote_for_post(s.post.id, 'downvote', True, None, SRC_API,
                      auth=bearer(s.voter))
        assert db.session.query(PostVote).filter_by(
            user_id=s.voter.id, post_id=s.post.id).count() == 1

        s.site.enable_downvotes = False
        db.session.commit()

        result = vote_for_post(s.post.id, 'reversal', True, None, SRC_API,
                               auth=bearer(s.voter))

        assert result == s.voter.id
        assert db.session.query(PostVote).filter_by(
            user_id=s.voter.id, post_id=s.post.id).count() == 1
    finally:
        _clear_votes_cast(s.voter.id)


def test_an_api_downvote_reversal_lands_when_downvotes_are_enabled(db_session):
    """The control for the test above: with downvotes on, the same reversal removes the vote."""
    s = seed_post_context()
    try:
        vote_for_post(s.post.id, 'downvote', True, None, SRC_API,
                      auth=bearer(s.voter))
        assert db.session.query(PostVote).filter_by(
            user_id=s.voter.id, post_id=s.post.id).count() == 1

        result = vote_for_post(s.post.id, 'reversal', True, None, SRC_API,
                               auth=bearer(s.voter))

        assert result == s.voter.id
        assert db.session.query(PostVote).filter_by(
            user_id=s.voter.id, post_id=s.post.id).count() == 0
    finally:
        _clear_votes_cast(s.voter.id)


def test_an_api_reversal_with_no_existing_vote_is_not_refused_by_the_gate(db_session):
    """There is nothing to take back, so nothing is refused, and no new vote is cast."""
    s = seed_post_context()
    try:
        result = vote_for_post(s.post.id, 'reversal', True, None, SRC_API,
                               auth=bearer(s.voter))

        assert result == s.voter.id
        assert db.session.query(PostVote).filter_by(
            user_id=s.voter.id, post_id=s.post.id).count() == 0
    finally:
        _clear_votes_cast(s.voter.id)


def test_an_api_reversal_still_works_for_a_permitted_voter(db_session):
    """The control for the refusals above: a voter who still has the permission can take the vote back."""
    s = seed_post_context()
    try:
        vote_for_post(s.post.id, 'upvote', True, None, SRC_API,
                      auth=bearer(s.voter))
        assert db.session.query(PostVote).filter_by(
            user_id=s.voter.id, post_id=s.post.id).count() == 1

        result = vote_for_post(s.post.id, 'reversal', True, None, SRC_API,
                               auth=bearer(s.voter))

        assert result == s.voter.id
        assert db.session.query(PostVote).filter_by(
            user_id=s.voter.id, post_id=s.post.id).count() == 0
    finally:
        _clear_votes_cast(s.voter.id)


def test_a_web_upvote_from_a_bot_renders_empty_voting_buttons(db_session, app):
    s = seed_post_context()
    s.voter.bot = True
    db.session.commit()

    with web_ctx(app, s.voter):
        result = vote_for_post(s.post.id, 'upvote', True, None, SRC_WEB)

    assert result.status_code == 200
    assert db.session.query(PostVote).filter_by(
        user_id=s.voter.id, post_id=s.post.id).count() == 0


def test_a_web_downvote_is_refused_when_downvotes_are_disabled(db_session, app):
    s = seed_post_context()
    s.site.enable_downvotes = False
    db.session.commit()

    with web_ctx(app, s.voter):
        result = vote_for_post(s.post.id, 'downvote', True, None, SRC_WEB)

    assert result.status_code == 200
    assert db.session.query(PostVote).filter_by(
        user_id=s.voter.id, post_id=s.post.id).count() == 0


def test_a_web_upvote_is_allowed_when_only_downvotes_are_disabled(db_session, app):
    """Shows that turning downvotes off is only asked about for a downvote."""
    s = seed_post_context()
    s.site.enable_downvotes = False
    db.session.commit()

    try:
        with web_ctx(app, s.voter):
            result = vote_for_post(s.post.id, 'upvote', True, None, SRC_WEB)

        assert result.status_code == 200
        assert db.session.query(PostVote).filter_by(
            user_id=s.voter.id, post_id=s.post.id).count() == 1
    finally:
        _clear_votes_cast(s.voter.id)


def test_a_web_downvote_is_allowed_when_nothing_blocks_it(db_session, app):
    s = seed_post_context()

    try:
        with web_ctx(app, s.voter):
            result = vote_for_post(s.post.id, 'downvote', True, None, SRC_WEB)

        assert result.status_code == 200
        vote = db.session.query(PostVote).filter_by(
            user_id=s.voter.id, post_id=s.post.id).one()
        assert vote.effect < 0
    finally:
        _clear_votes_cast(s.voter.id)


def test_the_masonry_template_is_chosen_when_a_style_is_requested(db_session, app):
    """The refusal and the success each choose a template; this is the refusal. A bot may do neither vote, so the plain
    template shows only the score and the masonry one shows nothing.
    """
    s = seed_post_context()
    s.voter.bot = True
    db.session.commit()

    with web_ctx(app, s.voter):
        plain = vote_for_post(s.post.id, 'upvote', True, None, SRC_WEB)
    with web_ctx(app, s.voter, query_string='style=masonry'):
        masonry = vote_for_post(s.post.id, 'upvote', True, None, SRC_WEB)

    assert plain.status_code == 200
    assert masonry.status_code == 200
    plain_body = plain.get_data(as_text=True)
    masonry_body = masonry.get_data(as_text=True)
    assert plain_body != masonry_body
    assert 'class="score"' in plain_body


def test_a_web_reversal_bypasses_the_upvote_gate_for_a_blocked_user(db_session, app):
    """With no vote to take back, a reversal passes the permission check even for a bot. The post being marked read is
    the proof, because the refusal returns before that, and both answers render the same buttons.
    """
    s = seed_post_context()
    s.voter.bot = True
    db.session.commit()

    with web_ctx(app, s.voter):
        result = vote_for_post(s.post.id, 'reversal', True, None, SRC_WEB)

    assert result.status_code == 200
    rows = db.session.execute(
        read_posts.select().where(read_posts.c.user_id == s.voter.id)).fetchall()
    assert {row.read_post_id for row in rows} == {s.post.id}
    assert db.session.query(PostVote).filter_by(
        user_id=s.voter.id, post_id=s.post.id).count() == 0


def test_a_web_reversal_is_refused_when_the_permission_that_cast_the_vote_is_gone(db_session, app):
    """The web twin of the API test: the direction comes straight from the URL, so it needs the same check. The row
    that is left is the proof.
    """
    s = seed_post_context()
    try:
        vote_for_post(s.post.id, 'upvote', True, None, SRC_API,
                      auth=bearer(s.voter))
        s.voter.bot = True
        db.session.commit()

        with web_ctx(app, s.voter):
            result = vote_for_post(s.post.id, 'reversal', True, None, SRC_WEB)

        assert result.status_code == 200
        assert db.session.query(PostVote).filter_by(
            user_id=s.voter.id, post_id=s.post.id).count() == 1
    finally:
        _clear_votes_cast(s.voter.id)


def test_a_web_reversal_still_works_for_a_permitted_voter(db_session, app):
    """The control for the test above."""
    s = seed_post_context()
    try:
        vote_for_post(s.post.id, 'upvote', True, None, SRC_API,
                      auth=bearer(s.voter))

        with web_ctx(app, s.voter):
            vote_for_post(s.post.id, 'reversal', True, None, SRC_WEB)

        assert db.session.query(PostVote).filter_by(
            user_id=s.voter.id, post_id=s.post.id).count() == 0
    finally:
        _clear_votes_cast(s.voter.id)


def test_a_banned_user_is_aborted_with_403(db_session, app):
    """Only a web reversal gets as far as this check: the API refuses a banned user's token, and an upvote or a
    downvote by a banned user is refused earlier, with the buttons.
    """
    from werkzeug.exceptions import Forbidden

    s = seed_post_context()
    s.voter.banned = True
    db.session.commit()

    with web_ctx(app, s.voter):
        with pytest.raises(Forbidden) as excinfo:
            vote_for_post(s.post.id, 'reversal', True, None, SRC_WEB)

    assert excinfo.value.code == 403
    assert db.session.query(PostVote).filter_by(
        user_id=s.voter.id, post_id=s.post.id).count() == 0


def test_a_vote_over_the_daily_quota_is_aborted_with_429(db_session, app):
    from app import redis_client
    from werkzeug.exceptions import TooManyRequests

    s = seed_post_context()
    redis_client.set(f'votes_cast_{date.today()}_{s.voter.id}',
                     str(app.config['VOTE_QUOTA'] + 1))

    try:
        with pytest.raises(TooManyRequests) as excinfo:
            vote_for_post(s.post.id, 'upvote', True, None, SRC_API,
                          auth=bearer(s.voter))

        assert excinfo.value.code == 429
        assert db.session.query(PostVote).filter_by(
            user_id=s.voter.id, post_id=s.post.id).count() == 0
    finally:
        _clear_votes_cast(s.voter.id)


def test_a_vote_exactly_at_the_daily_quota_is_refused(db_session, app):
    """A quota of N allows N votes, not N+1."""
    from app import redis_client
    from werkzeug.exceptions import TooManyRequests

    s = seed_post_context()
    redis_client.set(f'votes_cast_{date.today()}_{s.voter.id}',
                     str(app.config['VOTE_QUOTA']))

    try:
        with pytest.raises(TooManyRequests):
            vote_for_post(s.post.id, 'upvote', True, None, SRC_API,
                          auth=bearer(s.voter))

        assert db.session.query(PostVote).filter_by(
            user_id=s.voter.id, post_id=s.post.id).count() == 0
    finally:
        _clear_votes_cast(s.voter.id)


def test_a_vote_one_below_the_daily_quota_is_allowed(db_session, app):
    from app import redis_client

    s = seed_post_context()
    redis_client.set(f'votes_cast_{date.today()}_{s.voter.id}',
                     str(app.config['VOTE_QUOTA'] - 1))

    try:
        result = vote_for_post(s.post.id, 'upvote', True, None, SRC_API,
                               auth=bearer(s.voter))

        assert result == s.voter.id
        assert db.session.query(PostVote).filter_by(
            user_id=s.voter.id, post_id=s.post.id).count() == 1
    finally:
        _clear_votes_cast(s.voter.id)


def test_a_first_web_upvote_reports_the_post_as_recently_upvoted(db_session, app):
    s = seed_post_context()

    try:
        with web_ctx(app, s.voter):
            result = vote_for_post(s.post.id, 'upvote', True, None, SRC_WEB)

        assert result.status_code == 200
        body = result.get_data(as_text=True)
        assert 'voted_up' in body
        assert 'voted_down' not in body
        assert db.session.query(PostVote).filter_by(
            user_id=s.voter.id, post_id=s.post.id).count() == 1
    finally:
        _clear_votes_cast(s.voter.id)


def test_a_first_web_downvote_reports_the_post_as_recently_downvoted(db_session, app):
    s = seed_post_context()

    try:
        with web_ctx(app, s.voter):
            result = vote_for_post(s.post.id, 'downvote', True, None, SRC_WEB)

        assert result.status_code == 200
        body = result.get_data(as_text=True)
        assert 'voted_down' in body
        assert 'voted_up' not in body
        vote = db.session.query(PostVote).filter_by(
            user_id=s.voter.id, post_id=s.post.id).one()
        assert vote.effect < 0
    finally:
        _clear_votes_cast(s.voter.id)


def test_repeating_a_web_upvote_undoes_it_and_reports_neither_list(db_session, app):
    """The second upvote takes the first one back, so neither button may show as pressed."""
    s = seed_post_context()

    try:
        with web_ctx(app, s.voter):
            vote_for_post(s.post.id, 'upvote', True, None, SRC_WEB)

        with web_ctx(app, s.voter):
            result = vote_for_post(s.post.id, 'upvote', True, None, SRC_WEB)

        assert result.status_code == 200
        body = result.get_data(as_text=True)
        assert 'voted_up' not in body
        assert 'voted_down' not in body
        assert db.session.query(PostVote).filter_by(
            user_id=s.voter.id, post_id=s.post.id).count() == 0
    finally:
        _clear_votes_cast(s.voter.id)


def test_the_masonry_template_is_chosen_on_the_success_path_too(db_session, app):
    """The refusal has its own choice of template, tested above; this is the one after a vote. Two reversals with
    nothing to take back change no state, so the template is the only thing that can differ between the two answers.
    """
    s = seed_post_context()

    with web_ctx(app, s.voter, query_string='style=masonry'):
        masonry = vote_for_post(s.post.id, 'reversal', True, None, SRC_WEB)

    with web_ctx(app, s.voter):
        plain = vote_for_post(s.post.id, 'reversal', True, None, SRC_WEB)

    assert masonry.status_code == 200
    assert plain.status_code == 200
    masonry_body = masonry.get_data(as_text=True)
    plain_body = plain.get_data(as_text=True)
    assert masonry_body != plain_body
    assert 'style=masonry' in masonry_body
    assert 'style=masonry' not in plain_body
    assert db.session.query(PostVote).filter_by(
        user_id=s.voter.id, post_id=s.post.id).count() == 0


def test_voting_marks_the_post_read(db_session, app):
    s = seed_post_context()

    try:
        with web_ctx(app, s.voter):
            vote_for_post(s.post.id, 'upvote', True, None, SRC_WEB)

        rows = db.session.execute(
            read_posts.select().where(read_posts.c.user_id == s.voter.id)).fetchall()
        assert {row.read_post_id for row in rows} == {s.post.id}
    finally:
        _clear_votes_cast(s.voter.id)


def test_an_over_quota_vote_does_not_mark_the_post_read(db_session, app):
    """A refused vote must leave nothing behind, so the quota is checked before the post is marked read."""
    from app import redis_client
    from werkzeug.exceptions import TooManyRequests

    s = seed_post_context()
    redis_client.set(f'votes_cast_{date.today()}_{s.voter.id}',
                     str(app.config['VOTE_QUOTA'] + 1))

    try:
        with pytest.raises(TooManyRequests) as excinfo:
            vote_for_post(s.post.id, 'upvote', True, None, SRC_API,
                          auth=bearer(s.voter))

        assert excinfo.value.code == 429
        rows = db.session.execute(
            read_posts.select().where(read_posts.c.user_id == s.voter.id)).fetchall()
        assert rows == []
    finally:
        _clear_votes_cast(s.voter.id)



def _seed_poll(s, mode='single', choices=('a', 'b')):
    """A poll on the seeded post, one day from closing. The poll's primary key is the post id, so a test that needs a
    second poll must make another post.
    """
    from datetime import timedelta
    from app.models import utcnow

    # A local user without a private key may not reply, and so may not vote.
    s.voter.private_key, s.voter.public_key = a_keypair()
    poll = Poll(post_id=s.post.id, mode=mode, local_only=False,
               end_poll=utcnow() + timedelta(days=1))
    db.session.add(poll)
    for order, text in enumerate(choices):
        db.session.add(PollChoice(post_id=s.post.id, choice_text=text,
                                  sort_order=order, num_votes=0))
    db.session.commit()
    return poll


def test_a_single_mode_api_vote_records_one_choice(db_session):
    """The API sends a bare int, which `vote_for_poll` has to wrap in a list."""
    s = seed_post_context()
    _seed_poll(s, mode='single')
    choice = db.session.query(PollChoice).filter_by(post_id=s.post.id).order_by(
        PollChoice.sort_order).first()

    vote_for_poll(s.post.id, choice.id, SRC_API, auth=bearer(s.voter))

    votes = db.session.query(PollChoiceVote).filter_by(user_id=s.voter.id).all()
    assert {v.choice_id for v in votes} == {choice.id}
    db.session.refresh(choice)
    assert choice.num_votes == 1


def test_a_single_mode_web_vote_accepts_a_list(db_session, app):
    s = seed_post_context()
    _seed_poll(s, mode='single')
    choice = db.session.query(PollChoice).filter_by(post_id=s.post.id).order_by(
        PollChoice.sort_order).first()

    with web_ctx(app, s.voter):
        vote_for_poll(s.post.id, [choice.id], SRC_WEB)

    votes = db.session.query(PollChoiceVote).filter_by(user_id=s.voter.id).all()
    assert {v.choice_id for v in votes} == {choice.id}


def test_a_banned_user_cannot_vote_in_a_poll(db_session, app):
    """Only the web branch gets as far as this check: the API refuses a banned user's token."""
    from werkzeug.exceptions import Forbidden

    s = seed_post_context()
    _seed_poll(s, mode='single')
    choice = db.session.query(PollChoice).filter_by(post_id=s.post.id).first()
    s.voter.banned = True
    db.session.commit()

    with web_ctx(app, s.voter):
        with pytest.raises(Forbidden) as excinfo:
            vote_for_poll(s.post.id, choice.id, SRC_WEB)

    assert excinfo.value.code == 403
    assert db.session.query(PollChoiceVote).filter_by(user_id=s.voter.id).count() == 0


def test_a_second_single_mode_vote_raises_through_the_api(db_session):
    """The second vote names another choice, because the limit is one vote per poll, not one per choice."""
    s = seed_post_context()
    _seed_poll(s, mode='single')
    first, second = db.session.query(PollChoice).filter_by(
        post_id=s.post.id).order_by(PollChoice.sort_order).all()

    vote_for_poll(s.post.id, first.id, SRC_API, auth=bearer(s.voter))

    with pytest.raises(Exception, match='already voted'):
        vote_for_poll(s.post.id, second.id, SRC_API, auth=bearer(s.voter))

    assert db.session.query(PollChoiceVote).filter_by(user_id=s.voter.id).count() == 1


def test_a_second_single_mode_vote_is_silently_ignored_on_the_web(db_session, app):
    s = seed_post_context()
    _seed_poll(s, mode='single')
    first, second = db.session.query(PollChoice).filter_by(
        post_id=s.post.id).order_by(PollChoice.sort_order).all()

    with web_ctx(app, s.voter):
        vote_for_poll(s.post.id, [first.id], SRC_WEB)
        vote_for_poll(s.post.id, [second.id], SRC_WEB)

    assert db.session.query(PollChoiceVote).filter_by(user_id=s.voter.id).count() == 1


def test_too_many_choices_in_single_mode_raises_through_the_api(db_session):
    s = seed_post_context()
    _seed_poll(s, mode='single')
    first, second = db.session.query(PollChoice).filter_by(
        post_id=s.post.id).order_by(PollChoice.sort_order).all()

    with pytest.raises(Exception, match='single'):
        vote_for_poll(s.post.id, [first.id, second.id], SRC_API,
                      auth=bearer(s.voter))

    assert db.session.query(PollChoiceVote).filter_by(user_id=s.voter.id).count() == 0


def test_too_many_choices_in_single_mode_falls_through_on_the_web(db_session, app):
    """Records what happens today, not what should: only the first choice is counted. The web route sends a single id
    for this mode, so no form reaches it.
    """
    s = seed_post_context()
    _seed_poll(s, mode='single')
    first, second = db.session.query(PollChoice).filter_by(
        post_id=s.post.id).order_by(PollChoice.sort_order).all()

    with web_ctx(app, s.voter):
        vote_for_poll(s.post.id, [first.id, second.id], SRC_WEB)

    votes = db.session.query(PollChoiceVote).filter_by(user_id=s.voter.id).all()
    assert {v.choice_id for v in votes} == {first.id}


def test_no_choices_in_single_mode_raises_through_the_api(db_session):
    """The schema only requires the key to be there, so an empty list gets this far. It must be an error, not a silent
    success.
    """
    s = seed_post_context()
    _seed_poll(s, mode='single')

    with pytest.raises(Exception, match='single'):
        vote_for_poll(s.post.id, [], SRC_API, auth=bearer(s.voter))

    assert db.session.query(PollChoiceVote).filter_by(user_id=s.voter.id).count() == 0


def test_multiple_mode_records_every_choice(db_session, app):
    s = seed_post_context()
    _seed_poll(s, mode='multiple', choices=('a', 'b', 'c'))
    all_choices = db.session.query(PollChoice).filter_by(post_id=s.post.id).all()
    ids = {c.id for c in all_choices}

    with web_ctx(app, s.voter):
        vote_for_poll(s.post.id, sorted(ids), SRC_WEB)

    votes = db.session.query(PollChoiceVote).filter_by(user_id=s.voter.id).all()
    assert {v.choice_id for v in votes} == ids


def test_multiple_mode_accepts_the_string_ids_the_web_caller_sends(db_session, app):
    """In multiple mode the web route passes the form's strings on as they are."""
    s = seed_post_context()
    _seed_poll(s, mode='multiple', choices=('a', 'b'))
    choices = db.session.query(PollChoice).filter_by(post_id=s.post.id).all()
    ids = {c.id for c in choices}

    with web_ctx(app, s.voter):
        vote_for_poll(s.post.id, [str(i) for i in sorted(ids)], SRC_WEB)

    votes = db.session.query(PollChoiceVote).filter_by(user_id=s.voter.id).all()
    assert {v.choice_id for v in votes} == ids
    for c in choices:
        db.session.refresh(c)
    assert {c.num_votes for c in choices} == {1}


def test_multiple_mode_with_no_choices_records_nothing(db_session, app):
    """A form sent with nothing ticked gives an empty list."""
    s = seed_post_context()
    _seed_poll(s, mode='multiple')

    with web_ctx(app, s.voter):
        vote_for_poll(s.post.id, [], SRC_WEB)

    assert db.session.query(PollChoiceVote).filter_by(user_id=s.voter.id).count() == 0


def test_an_api_vote_for_another_polls_choice_is_rejected(db_session):
    s = seed_post_context()
    _seed_poll(s, mode='single')
    other_post = make_post(s.community, s.author, 'https://local.example/p/other')
    from datetime import timedelta
    from app.models import utcnow
    other_poll = Poll(post_id=other_post.id, mode='single', local_only=False,
                      end_poll=utcnow() + timedelta(days=1))
    db.session.add(other_poll)
    db.session.add(PollChoice(post_id=other_post.id, choice_text='foreign',
                              sort_order=0, num_votes=0))
    db.session.commit()
    foreign = db.session.query(PollChoice).filter_by(post_id=other_post.id).one()

    with pytest.raises(Exception, match='does not belong to this poll'):
        vote_for_poll(s.post.id, foreign.id, SRC_API, auth=bearer(s.voter))

    assert db.session.query(PollChoiceVote).filter_by(user_id=s.voter.id).count() == 0
    db.session.refresh(foreign)
    assert foreign.num_votes == 0


def test_a_nonexistent_choice_id_does_not_dereference_none(db_session):
    """Without the check, looking the choice up gives None and the vote fails with an AttributeError."""
    s = seed_post_context()
    _seed_poll(s, mode='single')
    highest = db.session.query(PollChoice).order_by(PollChoice.id.desc()).first()

    with pytest.raises(Exception, match='does not belong to this poll'):
        vote_for_poll(s.post.id, highest.id + 1000, SRC_API,
                      auth=bearer(s.voter))

    assert db.session.query(PollChoiceVote).filter_by(user_id=s.voter.id).count() == 0


def test_the_membership_filter_keeps_every_legitimate_choice(db_session, app):
    """Only the foreign choice is dropped, not the whole vote."""
    s = seed_post_context()
    _seed_poll(s, mode='multiple', choices=('a', 'b'))
    other_post = make_post(s.community, s.author, 'https://local.example/p/other')
    from datetime import timedelta
    from app.models import utcnow
    db.session.add(Poll(post_id=other_post.id, mode='single', local_only=False,
                        end_poll=utcnow() + timedelta(days=1)))
    db.session.add(PollChoice(post_id=other_post.id, choice_text='foreign',
                              sort_order=0, num_votes=0))
    db.session.commit()
    mine = {c.id for c in db.session.query(PollChoice).filter_by(post_id=s.post.id)}
    foreign = db.session.query(PollChoice).filter_by(post_id=other_post.id).one()

    with web_ctx(app, s.voter):
        vote_for_poll(s.post.id, sorted(mine) + [foreign.id], SRC_WEB)

    votes = db.session.query(PollChoiceVote).filter_by(user_id=s.voter.id).all()
    assert {v.choice_id for v in votes} == mine
    db.session.refresh(foreign)
    assert foreign.num_votes == 0


def test_the_membership_filter_keeps_string_ids_when_one_is_foreign(db_session, app):
    """The web route sends strings, and dropping the foreign choice filters the list again. If that comparison did not
    convert the ids, every choice would be dropped, with no error.
    """
    s = seed_post_context()
    _seed_poll(s, mode='multiple', choices=('a', 'b'))
    other_post = make_post(s.community, s.author, 'https://local.example/p/other')
    from datetime import timedelta
    from app.models import utcnow
    db.session.add(Poll(post_id=other_post.id, mode='single', local_only=False,
                        end_poll=utcnow() + timedelta(days=1)))
    db.session.add(PollChoice(post_id=other_post.id, choice_text='foreign',
                              sort_order=0, num_votes=0))
    db.session.commit()
    mine = {c.id for c in db.session.query(PollChoice).filter_by(post_id=s.post.id)}
    foreign = db.session.query(PollChoice).filter_by(post_id=other_post.id).one()

    with web_ctx(app, s.voter):
        vote_for_poll(s.post.id, [str(i) for i in sorted(mine) + [foreign.id]],
                      SRC_WEB)

    votes = db.session.query(PollChoiceVote).filter_by(user_id=s.voter.id).all()
    assert {v.choice_id for v in votes} == mine
    db.session.refresh(foreign)
    assert foreign.num_votes == 0


def test_a_web_single_mode_vote_for_only_a_foreign_choice_is_refused(db_session, app):
    """The route reads False as "do not say the vote was cast"."""
    s = seed_post_context()
    _seed_poll(s, mode='single')
    other_post = make_post(s.community, s.author, 'https://local.example/p/other')
    from datetime import timedelta
    from app.models import utcnow
    db.session.add(Poll(post_id=other_post.id, mode='single', local_only=False,
                        end_poll=utcnow() + timedelta(days=1)))
    db.session.add(PollChoice(post_id=other_post.id, choice_text='foreign',
                              sort_order=0, num_votes=0))
    db.session.commit()
    foreign = db.session.query(PollChoice).filter_by(post_id=other_post.id).one()

    with web_ctx(app, s.voter):
        result = vote_for_poll(s.post.id, foreign.id, SRC_WEB)
        flashed = get_flashed_messages(with_categories=True)

    assert result is False
    assert [category for category, _ in flashed] == ['error']
    assert db.session.query(PollChoiceVote).filter_by(user_id=s.voter.id).count() == 0


def test_a_web_single_mode_vote_for_a_non_integer_choice_is_refused(db_session, app):
    s = seed_post_context()
    _seed_poll(s, mode='single')

    with web_ctx(app, s.voter):
        result = vote_for_poll(s.post.id, ['banana'], SRC_WEB)
        flashed = get_flashed_messages(with_categories=True)

    assert result is False
    assert [category for category, _ in flashed] == ['error']
    assert db.session.query(PollChoiceVote).filter_by(user_id=s.voter.id).count() == 0


def test_an_api_single_mode_vote_for_a_non_integer_choice_is_refused(db_session):
    """A refusal the route can turn into a 400, not a ValueError."""
    s = seed_post_context()
    _seed_poll(s, mode='single')

    with pytest.raises(Exception, match='does not belong to this poll'):
        vote_for_poll(s.post.id, ['banana'], SRC_API, auth=bearer(s.voter))

    assert db.session.query(PollChoiceVote).filter_by(user_id=s.voter.id).count() == 0


def test_a_web_poll_vote_from_a_user_banned_from_the_community_is_refused(db_session, app):
    """Voting in a poll needs the same permission as replying to its post."""
    s = seed_post_context()
    _seed_poll(s, mode='single')
    db.session.add(CommunityBan(community_id=s.community.id, user_id=s.voter.id))
    db.session.commit()
    first = db.session.query(PollChoice).filter_by(
        post_id=s.post.id).order_by(PollChoice.sort_order).first()

    with web_ctx(app, s.voter):
        result = vote_for_poll(s.post.id, first.id, SRC_WEB)
        flashed = get_flashed_messages(with_categories=True)

    assert result is False
    assert [category for category, _ in flashed] == ['error']
    assert db.session.query(PollChoiceVote).filter_by(user_id=s.voter.id).count() == 0


def test_an_api_poll_vote_from_a_user_banned_from_commenting_is_refused(db_session):
    s = seed_post_context()
    _seed_poll(s, mode='single')
    s.voter.ban_comments = True
    db.session.commit()
    first = db.session.query(PollChoice).filter_by(
        post_id=s.post.id).order_by(PollChoice.sort_order).first()

    with pytest.raises(Exception, match='not allowed to vote'):
        vote_for_poll(s.post.id, [first.id], SRC_API, auth=bearer(s.voter))

    assert db.session.query(PollChoiceVote).filter_by(user_id=s.voter.id).count() == 0


def test_resubmitting_multiple_mode_choices_does_not_federate_again(db_session, app):
    """A choice that was already recorded must not be sent again, or other servers would count votes that this one does
    not have.
    """
    calls = []
    s = seed_post_context()
    _seed_poll(s, mode='multiple', choices=('a', 'b'))
    ids = sorted(c.id for c in
                 db.session.query(PollChoice).filter_by(post_id=s.post.id))

    import app.shared.post as post_module
    original = post_module.task_selector

    def counting_task_selector(task_key, **kwargs):
        calls.append(task_key)
        return original(task_key, **kwargs)

    post_module.task_selector = counting_task_selector
    try:
        with web_ctx(app, s.voter):
            vote_for_poll(s.post.id, ids, SRC_WEB)
        first_round = len(calls)

        with web_ctx(app, s.voter):
            vote_for_poll(s.post.id, ids, SRC_WEB)
    finally:
        post_module.task_selector = original

    assert first_round == 2
    assert len(calls) == 2, \
        'the repeat submission federated votes that were never recorded'
    assert db.session.query(PollChoiceVote).filter_by(user_id=s.voter.id).count() == 2


def test_bookmarking_a_post_that_does_not_resolve_raises_no_result_found(db_session):
    """`read_posts` has a foreign key to the post, so an unknown id must be refused before anything is written. The web
    route answers this exception with a 404.
    """
    from sqlalchemy.orm.exc import NoResultFound
    s = seed_post_context()

    with pytest.raises(NoResultFound):
        bookmark_post(s.post.id + 1000, SRC_API, auth=bearer(s.voter))

    assert db.session.query(PostBookmark).count() == 0
    assert db.session.execute(read_posts.select()).fetchall() == []


def test_removing_a_bookmark_of_a_post_that_does_not_resolve_raises_no_result_found(db_session):
    from sqlalchemy.orm.exc import NoResultFound
    s = seed_post_context()
    bookmark_post(s.post.id, SRC_API, auth=bearer(s.voter))

    with pytest.raises(NoResultFound):
        remove_bookmark_post(s.post.id + 1000, SRC_API, auth=bearer(s.voter))

    assert db.session.query(PostBookmark).filter_by(
        post_id=s.post.id, user_id=s.voter.id).count() == 1


def test_a_web_multiple_mode_vote_naming_only_foreign_choices_records_nothing(db_session, app):
    s = seed_post_context()
    _seed_poll(s, mode='multiple', choices=('a', 'b'))
    other_post = make_post(s.community, s.author, 'https://local.example/p/other')
    from datetime import timedelta
    from app.models import utcnow
    db.session.add(Poll(post_id=other_post.id, mode='multiple', local_only=False,
                        end_poll=utcnow() + timedelta(days=1)))
    db.session.add(PollChoice(post_id=other_post.id, choice_text='foreign',
                              sort_order=0, num_votes=0))
    db.session.commit()
    foreign = db.session.query(PollChoice).filter_by(post_id=other_post.id).one()

    with web_ctx(app, s.voter):
        result = vote_for_poll(s.post.id, [str(foreign.id)], SRC_WEB)

    assert result is None
    assert db.session.query(PollChoiceVote).filter_by(user_id=s.voter.id).count() == 0
    db.session.refresh(foreign)
    assert foreign.num_votes == 0
