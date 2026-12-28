"""Display and ranking helpers in `app/models.py`: the 'hot' ranking, what a downvote costs a new post, the YouTube
embed URL, a poll choice's percentage, and how the modlog words and links its entries.
"""
from datetime import timedelta
from types import SimpleNamespace

import pytest
from flask import g

from app import db
from app.models import ModLog, Poll, PollChoice, Post, PostVote, Site, utcnow
from tests.factories import (make_community, make_community_member, make_post, make_user)


@pytest.fixture
def env(app, api_baseline):
    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    community = make_community('rankland')
    author = make_user(api_baseline.instance_local, 'rankauthor', local=True)
    voter = make_user(api_baseline.instance_local, 'rankvoter', local=True)
    db.session.commit()
    make_community_member(author, community)
    post = make_post(community, author, ap_id='https://test.piefed.local/r/1')
    db.session.commit()
    return SimpleNamespace(app=app, community=community, author=author, voter=voter,
                           post=post, baseline=api_baseline)


class TestTheHotRanking:
    """A post's score moves its rank by a logarithm and its age moves it linearly, so a new post with few votes can
    outrank an old one with many.
    """

    def test_a_higher_score_ranks_higher_at_the_same_moment(self, env):
        now = utcnow()

        assert env.post.post_ranking(100, now) > env.post.post_ranking(10, now)

    def test_a_newer_post_ranks_higher_at_the_same_score(self, env):
        now = utcnow()

        assert env.post.post_ranking(10, now) > \
            env.post.post_ranking(10, now - timedelta(days=1))

    def test_a_negative_score_ranks_below_a_positive_one(self, env):
        """The size of the score must count downwards too."""
        now = utcnow()

        assert env.post.post_ranking(-10, now) < env.post.post_ranking(10, now)

    def test_a_score_of_zero_is_ranked_by_age_alone(self, env):
        """As a score of one is, whose logarithm is zero. An hour is worth 3600/45000, whatever the score."""
        now = utcnow()

        assert env.post.post_ranking(0, now) == env.post.post_ranking(1, now)
        assert env.post.post_ranking(0, now) - env.post.post_ranking(0, now - timedelta(hours=1)) == \
            pytest.approx(3600 / 45000, abs=1e-6)

    def test_a_null_score_is_treated_as_one(self, env):
        """The column is nullable, and an exception here would break the sort of every listing."""
        now = utcnow()

        assert env.post.post_ranking(None, now) == env.post.post_ranking(1, now)

    def test_a_null_date_is_treated_as_now(self, env):
        ranking = env.post.post_ranking(10, None)

        assert ranking == pytest.approx(env.post.post_ranking(10, utcnow()), abs=1e-3)

    def test_the_epoch_seconds_helper_counts_from_the_stored_epoch(self, env):
        """Microseconds count, so posts a fraction of a second apart do not tie."""
        moment = env.post.epoch + timedelta(days=1, seconds=2, microseconds=500000)

        assert env.post.epoch_seconds(moment) == pytest.approx(86402.5)


class TestWhatADownvoteCostsANewPost:
    """The stored `score` moves by one per vote. `spicy_score` adds the extra weight of early votes, and the ranking
    reads that.
    """

    @pytest.fixture(autouse=True)
    def amplifiers(self, env, monkeypatch):
        """The multipliers default to 1.0, which would hide the amplification, so give each band its own value."""
        monkeypatch.setitem(env.app.config, 'SPICY_UNDER_30', 3.0)
        monkeypatch.setitem(env.app.config, 'SPICY_UNDER_60', 2.0)
        return env

    def _vote(self, env, direction='downvote'):
        env.post.vote(env.voter, direction, None)
        db.session.commit()
        db.session.refresh(env.post)

    def test_a_downvote_on_a_new_post_is_amplified_in_its_spicy_score(self, env):
        """The stored score counts the vote once; only `spicy_score` amplifies it."""
        before = env.post.score or 0

        self._vote(env)

        assert env.post.down_votes == 1
        assert env.post.score == before - 1
        assert env.post.spicy_score() == pytest.approx(before - env.app.config['SPICY_UNDER_30'])

    def test_a_post_past_thirty_votes_moves_its_score_by_one(self, env):
        """tests/test_models_voting.py covers the multiplier of each band."""
        env.post.up_votes = 40
        env.post.down_votes = 0
        env.post.score = 40
        db.session.commit()

        self._vote(env)

        assert env.post.score == 39

    def test_a_post_past_sixty_votes_is_not_amplified_at_all(self, env):
        env.post.up_votes = 70
        env.post.down_votes = 0
        env.post.score = 70
        db.session.commit()

        self._vote(env)

        assert env.post.score == 69

    def test_the_vote_row_records_the_true_effect_not_the_amplified_one(self, env):
        """A later Undo reverses this value, so an amplified one would take off the wrong amount."""
        self._vote(env)

        vote = PostVote.query.filter_by(user_id=env.voter.id,
                                        post_id=env.post.id).one()
        assert vote.effect == -1.0


class TestTheYoutubeEmbedUrl:
    """`youtube_embed` turns a watch URL into the id and query the player needs. `rel=0` asks YouTube not to suggest
    other channels' videos.
    """

    @staticmethod
    def _query(embed):
        from urllib.parse import parse_qs

        return parse_qs(embed.split('?', 1)[1]) if '?' in embed else {}

    def _embed(self, env, url, rel=False):
        env.post.url = url
        db.session.commit()
        return env.post.youtube_embed(rel=rel) if rel else env.post.youtube_embed()

    def test_a_watch_url_gives_the_id(self, env):
        assert self._embed(env, 'https://www.youtube.com/watch?v=abc123').startswith(
            'abc123')

    def test_a_timestamp_becomes_start(self, env):
        """The player ignores `t` and honours `start`. The query is parsed because `t=90` is also part of `start=90`."""
        embed = self._embed(env, 'https://www.youtube.com/watch?v=abc123&t=90')

        # `rel` defaults to True on the method, so `rel=0` is in every answer.
        assert self._query(embed) == {'start': ['90'], 'rel': ['0']}

    def test_a_shorts_url_gives_the_id_too(self, env):
        """The id is in the path here, not in the query."""
        assert self._embed(
            env, 'https://www.youtube.com/shorts/xyz789').startswith('xyz789')

    def test_a_shorts_timestamp_is_renamed_as_well(self, env):
        """The two URL shapes are separate branches, and each renames `t` itself."""
        embed = self._embed(env, 'https://www.youtube.com/shorts/xyz789?t=45')

        assert self._query(embed) == {'start': ['45'], 'rel': ['0']}

    def test_rel_zero_is_added_when_asked_for(self, env):
        embed = self._embed(env, 'https://www.youtube.com/shorts/xyz789', rel=True)

        assert 'rel=0' in embed

    def test_a_url_that_is_not_youtube_embeds_nothing(self, env):
        assert self._embed(env, 'https://example.com/video') == ''


class TestAPollChoicesPercentage:
    """`PollChoice.percentage`."""

    def test_the_share_is_floored(self, env):
        """Rounding down keeps the bars from totalling more than 100."""
        choice = PollChoice(post_id=env.post.id, choice_text='one', sort_order=1,
                            num_votes=1)
        db.session.add(choice)
        db.session.commit()

        assert choice.percentage(3) == 33

    def test_every_vote_on_one_choice_is_a_hundred(self, env):
        choice = PollChoice(post_id=env.post.id, choice_text='one', sort_order=1,
                            num_votes=7)
        db.session.add(choice)
        db.session.commit()

        assert choice.percentage(7) == 100

    def test_a_choice_nobody_picked_is_zero(self, env):
        choice = PollChoice(post_id=env.post.id, choice_text='one', sort_order=1,
                            num_votes=0)
        db.session.add(choice)
        db.session.commit()

        assert choice.percentage(5) == 0


class TestHowTheModlogDescribesItself:
    """The text and the link that `ModLog` gives an entry."""

    def _entry(self, env, action, link='post/1'):
        entry = ModLog(user_id=env.author.id, type='mod', action=action, public=True,
                       link=link, link_text='a thing')
        db.session.add(entry)
        db.session.commit()
        return entry

    def test_a_known_action_is_translated(self, env):
        assert self._entry(env, 'delete_post').action_to_str() != 'delete_post'

    def test_an_unknown_action_is_shown_as_it_was_stored(self, env):
        """The raw name is better than a blank when an action has no label."""
        assert self._entry(env, 'some_future_action').action_to_str() == \
            'some_future_action'

    @pytest.mark.parametrize('action', ['add_mod', 'remove_mod', 'delete_user',
                                        'undelete_user', 'ban_user'])
    def test_a_user_action_link_is_prefixed(self, env, action):
        """These actions store a bare username as their link, which would otherwise not lead to a user's page."""
        assert self._entry(env, action, link='someone').get_correct_link() == 'u/someone'

    def test_a_link_that_already_names_a_user_is_left_alone(self, env):
        """Some callers already store the prefix."""
        assert self._entry(env, 'ban_user', link='u/someone').get_correct_link() == \
            'u/someone'

    def test_a_post_action_link_is_left_alone(self, env):
        assert self._entry(env, 'delete_post', link='post/1').get_correct_link() == \
            'post/1'


def test_a_vote_ranks_a_backfilled_post_by_when_it_was_published(env):
    """`created_at` is when the content arrived here; `posted_at` is when its server published it. Ranking a backfilled
    post by its arrival would move an old one to the top.
    """
    from datetime import timedelta
    env.post.posted_at = utcnow() - timedelta(days=30)
    env.post.created_at = utcnow()
    db.session.commit()

    env.post.vote(env.voter, 'upvote', None)
    db.session.commit()
    db.session.refresh(env.post)

    assert env.post.ranking == env.post.post_ranking(env.post.score + env.post.reply_count, env.post.posted_at)
    assert env.post.ranking < env.post.post_ranking(env.post.score + env.post.reply_count, env.post.created_at)
