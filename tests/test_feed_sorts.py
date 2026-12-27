"""The sort orders of get_deduped_post_ids, post_ids_to_models and instance_sticky_posts in app/utils.py, and the
`top_*` windows of the first. Each function has its own chain of sorts.

The tests set the ranking columns directly, to values whose right order is the reverse of insertion order.
`make_post_vote` only inserts a row and moves none of them.

'top' is two different orders: get_deduped_post_ids and post_ids_to_models use Post.score, and instance_sticky_posts
uses up_votes - down_votes. TestTopOrderingDivergesBetweenImplementations shows them disagreeing.
"""

from datetime import timedelta

import pytest

from app import db
from app.models import utcnow
from app.utils import instance_sticky_posts, post_ids_to_models
from tests.factories import feed_ids as _feed_ids
from tests.factories import make_community, make_feed_viewer, make_instance, make_post, make_user

SORTS = ['', 'hot', 'scaled', 'top', 'new', 'old', 'active']

# Fields of every seeded post unless overridden, chosen so that no sort's own WHERE clause drops a post by accident:
# 'active' wants replies, and 'scaled' wants no bot.
BASE_FIELDS = dict(reply_count=1, from_bot=False, ranking=0.0, ranking_scaled=0.0,
                   score=0, up_votes=0, down_votes=0)


def _seed_post(community, author, ap_id, **overrides):
    """A post with every ordering field set directly, without vote()'s recalculation."""
    now = utcnow()
    post = make_post(community, author, ap_id)
    fields = dict(BASE_FIELDS, posted_at=now, last_active=now)
    fields.update(overrides)
    for name, value in fields.items():
        setattr(post, name, value)
    db.session.commit()
    return post


def _setup(prefix, with_viewer=False):
    """An author, a community and, with `with_viewer`, a viewer. The instance and a user come first, as the later rows'
    foreign keys point at id 1.
    """
    make_instance(f'{prefix}.example')
    author = make_user(None, f'{prefix}author', local=True)
    viewer = make_feed_viewer(None, f'{prefix}viewer', local=True) if with_viewer else None
    community = make_community(f'{prefix}community')
    return (author, viewer, community) if with_viewer else (author, community)


def _order_values(sort):
    """(field, value for post_a, value for post_b) such that, with post_a seeded first, the right order for `sort` is
    always [b, a], the reverse of insertion order.
    """
    now = utcnow()
    earlier = now - timedelta(hours=2)
    return {
        '': ('ranking', 1.0, 2.0),          # DESC
        'hot': ('ranking', 1.0, 2.0),       # DESC
        'scaled': ('ranking_scaled', 1.0, 2.0),  # DESC
        'top': ('score', 1, 2),             # DESC
        'new': ('posted_at', earlier, now),      # DESC: more recent first
        'old': ('posted_at', now, earlier),      # ASC: earlier first
        'active': ('last_active', earlier, now), # DESC: more recently active first
    }[sort]


# instance_sticky_posts sorts 'top' by up_votes - down_votes, not score
STICKY_TOP_FIELD = ('up_votes', 1, 2)


def feed_ids(app, viewer, sort, community):
    """tests.factories.feed_ids for one community, with this file's argument order."""
    return _feed_ids(app, viewer, [community.id], sort)


class TestGetDedupedPostIdsSorts:
    """The order of get_deduped_post_ids for each sort."""

    @pytest.mark.parametrize('sort', SORTS)
    def test_returns_every_requested_post(self, app, db_session, redis_double, sort):
        """Fails when one sort's own WHERE clause, such as that of 'scaled', leaks onto another."""
        author, viewer, community = _setup('getall', with_viewer=True)
        posts = [_seed_post(community, author, f'https://getall.example/{i}') for i in range(3)]

        ids = feed_ids(app, viewer, sort, community)

        assert set(ids) == {p.id for p in posts}

    @pytest.mark.parametrize('sort', SORTS)
    def test_orders_by_the_sort_specific_field(self, app, db_session, redis_double, sort):
        author, viewer, community = _setup('getorder', with_viewer=True)
        field, value_a, value_b = _order_values(sort)
        post_a = _seed_post(community, author, 'https://getorder.example/a', **{field: value_a})
        post_b = _seed_post(community, author, 'https://getorder.example/b', **{field: value_b})

        ids = feed_ids(app, viewer, sort, community)

        assert ids == [post_b.id, post_a.id]


class TestGetDedupedPostIdsScaledAlsoFilters:
    """'scaled' is a filter too: it leaves out posts by bots, and any post without a ranking_scaled."""

    def test_a_null_ranking_scaled_can_no_longer_be_written(self, app, db_session,
                                                            redis_double):
        """The column is NOT NULL because a page keyed on a nullable column would silently drop its rows."""
        from sqlalchemy.exc import IntegrityError

        author, viewer, community = _setup('scalednull', with_viewer=True)
        post = _seed_post(community, author, 'https://scalednull.example/2',
                          ranking_scaled=1.0)
        post.ranking_scaled = None
        with pytest.raises(IntegrityError):
            db.session.commit()
        db.session.rollback()

    def test_a_post_with_a_scaled_ranking_is_present(self, app, db_session,
                                                     redis_double):
        author, viewer, community = _setup('scaledok', with_viewer=True)
        included = _seed_post(community, author, 'https://scaledok.example/1',
                              ranking_scaled=1.0)
        assert included.id in feed_ids(app, viewer, 'scaled', community)

    def test_a_post_from_a_bot_is_absent(self, app, db_session, redis_double):
        author, viewer, community = _setup('scaledbot', with_viewer=True)
        excluded = _seed_post(community, author, 'https://scaledbot.example/1', from_bot=True)
        included = _seed_post(community, author, 'https://scaledbot.example/2', from_bot=False)

        ids = feed_ids(app, viewer, 'scaled', community)

        assert excluded.id not in ids
        assert included.id in ids


class TestPostIdsToModelsSorts:
    """The order of post_ids_to_models for each sort."""

    @pytest.mark.parametrize('sort', SORTS)
    def test_returns_every_requested_post(self, db_session, sort):
        author, community = _setup('modelsall')
        posts = [_seed_post(community, author, f'https://modelsall.example/{i}') for i in range(3)]

        result = post_ids_to_models([p.id for p in posts], sort).all()

        assert {p.id for p in result} == {p.id for p in posts}

    @pytest.mark.parametrize('sort', SORTS)
    def test_orders_by_the_sort_specific_field(self, db_session, sort):
        author, community = _setup('modelsorder')
        field, value_a, value_b = _order_values(sort)
        post_a = _seed_post(community, author, 'https://modelsorder.example/a', **{field: value_a})
        post_b = _seed_post(community, author, 'https://modelsorder.example/b', **{field: value_b})

        result = post_ids_to_models([post_a.id, post_b.id], sort).all()

        assert [p.id for p in result] == [post_b.id, post_a.id]


class TestInstanceStickyPostsSorts:
    """The order of instance_sticky_posts for each sort. Its 'top' is by votes and not by score."""

    @pytest.mark.parametrize('sort', SORTS)
    def test_returns_every_requested_post(self, db_session, sort):
        author, community = _setup('stickyall')
        posts = [_seed_post(community, author, f'https://stickyall.example/{i}', instance_sticky=True)
                for i in range(3)]

        result = instance_sticky_posts(sort)

        assert {p.id for p in result} == {p.id for p in posts}

    @pytest.mark.parametrize('sort', SORTS)
    def test_orders_by_the_sort_specific_field(self, db_session, sort):
        author, community = _setup('stickyorder')
        field, value_a, value_b = STICKY_TOP_FIELD if sort == 'top' else _order_values(sort)
        post_a = _seed_post(community, author, 'https://stickyorder.example/a', instance_sticky=True,
                            **{field: value_a})
        post_b = _seed_post(community, author, 'https://stickyorder.example/b', instance_sticky=True,
                            **{field: value_b})

        result = instance_sticky_posts(sort)

        assert [p.id for p in result] == [post_b.id, post_a.id]


class TestTopOrderingDivergesBetweenImplementations:
    """The two 'top' orders are not interchangeable. Score and votes are set apart by hand here, to show it."""

    def test_the_two_top_orderings_disagree_for_the_same_posts(self, db_session):
        author, community = _setup('diverge')
        # score ranks x above y; the vote difference ranks y above x
        post_x = _seed_post(community, author, 'https://diverge.example/x', instance_sticky=True,
                            score=10, up_votes=1, down_votes=1)
        post_y = _seed_post(community, author, 'https://diverge.example/y', instance_sticky=True,
                            score=1, up_votes=5, down_votes=0)

        by_score = post_ids_to_models([post_x.id, post_y.id], 'top').all()
        by_votes = instance_sticky_posts('top')

        assert [p.id for p in by_score] == [post_x.id, post_y.id]
        assert [p.id for p in by_votes] == [post_y.id, post_x.id]


# Each time-bounded `top_*` sort with its own window, so a wrong number in any one of them fails.
TOP_WINDOWS = [
    ('top_1h', timedelta(hours=1)),
    ('top_6h', timedelta(hours=6)),
    ('top_12h', timedelta(hours=12)),
    ('top', timedelta(hours=24)),
    ('top_1w', timedelta(days=7)),
    ('top_1m', timedelta(days=28)),
    ('top_1y', timedelta(days=365)),
]

# get_deduped_post_ids reads the clock again after a test has set posted_at, so the exact boundary cannot be reproduced.
# The posts are seeded this far to either side of it.
BOUNDARY_MARGIN = timedelta(seconds=30)


class TestGetDedupedPostIdsTopWindows:
    """One post just inside each window and one just outside. A window that is shorter or longer fails."""

    @pytest.mark.parametrize('sort,window', TOP_WINDOWS)
    def test_post_just_inside_the_window_is_returned(self, app, db_session, redis_double, sort, window):
        author, viewer, community = _setup(f'topin{sort.replace("_", "")}', with_viewer=True)
        inside = _seed_post(community, author, f'https://topin{sort}.example/inside',
                            posted_at=utcnow() - window + BOUNDARY_MARGIN)

        ids = feed_ids(app, viewer, sort, community)

        assert inside.id in ids

    @pytest.mark.parametrize('sort,window', TOP_WINDOWS)
    def test_post_just_outside_the_window_is_absent(self, app, db_session, redis_double, sort, window):
        author, viewer, community = _setup(f'topout{sort.replace("_", "")}', with_viewer=True)
        outside = _seed_post(community, author, f'https://topout{sort}.example/outside',
                             posted_at=utcnow() - window - BOUNDARY_MARGIN)

        ids = feed_ids(app, viewer, sort, community)

        assert outside.id not in ids


class TestGetDedupedPostIdsTopAll:
    """top_all has no cutoff at all. Only a post older than every window tells that from a very long cutoff."""

    def test_a_very_old_post_is_returned_by_top_all_but_not_top_1y(self, app, db_session, redis_double):
        author, viewer, community = _setup('topallold', with_viewer=True)
        very_old = _seed_post(community, author, 'https://topall.example/ancient',
                              posted_at=utcnow() - timedelta(days=1000))

        all_ids = feed_ids(app, viewer, 'top_all', community)
        year_ids = feed_ids(app, viewer, 'top_1y', community)

        assert very_old.id in all_ids
        assert very_old.id not in year_ids


class TestGetDedupedPostIdsTopFallthrough:
    """An unrecognised `top...` value gets the 24-hour window of 'top', and is neither refused nor unbounded. This pins
    what the code does, which may not be what was meant.
    """

    def test_an_unrecognised_top_value_gets_the_24_hour_fallback_cutoff(self, app, db_session, redis_double):
        author, viewer, community = _setup('topfall', with_viewer=True)
        now = utcnow()
        inside = _seed_post(community, author, 'https://topfall.example/inside',
                            posted_at=now - timedelta(hours=24) + BOUNDARY_MARGIN)
        outside = _seed_post(community, author, 'https://topfall.example/outside',
                             posted_at=now - timedelta(hours=24) - BOUNDARY_MARGIN)

        ids = feed_ids(app, viewer, 'top_nonsense', community)

        assert inside.id in ids
        assert outside.id not in ids
