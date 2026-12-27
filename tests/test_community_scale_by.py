"""`Community.scale_by`: the small-community boost added to a post's ranking to make `ranking_scaled`, and so part of
the feed order. Covers every band at its boundaries, the two early returns, and the property the bands exist for: the
boost never grows with size.
"""
import pytest
from unittest.mock import patch

from app.models import Community


def scale_with(count, largest):
    """Run `scale_by` on an unsaved community. It reads only `subscriptions_count` and the cached top-15% average, so
    the average is patched and nothing is stored.
    """
    community = Community(subscriptions_count=count)
    with patch('app.models._large_community_subscribers', return_value=largest):
        return community.scale_by()


class TestTheSmallestCommunities:
    @pytest.mark.parametrize('count', [0, 1])
    @pytest.mark.parametrize('largest', [21, 40, 100, 1000, 10000])
    def test_they_get_the_largest_boost(self, app, count, largest):
        """One subscriber is what a community has the moment it is created, so this is the common case."""
        assert scale_with(count, largest) == 4

    @pytest.mark.parametrize('count', [0, 1])
    def test_the_fast_path_agrees_with_the_computation(self, app, count):
        """The early return only skips a cached query, so it must answer what the bands below it would: the same as for
        two subscribers.
        """
        largest = 100
        influence = count / largest

        assert influence < 0.05   # the band the slow path would take
        assert scale_with(count, largest) == scale_with(2, largest) == 4

    @pytest.mark.parametrize('largest', [1, 5, 20])
    def test_a_tiny_instance_is_where_the_old_value_looked_right(self, app,
                                                                largest):
        """With an average of 20 or less, two subscribers are too large a share for the top band, but one subscriber
        still takes it: the early return looks at the community's size, not the instance's.
        """
        assert scale_with(2, largest) <= 3
        assert scale_with(1, largest) == 4


class TestWhenThereIsNoLargestCommunity:
    @pytest.mark.parametrize('largest', [None, 0])
    def test_no_boost_at_all(self, app, largest):
        """The average is None or 0 on an empty instance, and must not be divided by."""
        assert scale_with(5, largest) == 0

    @pytest.mark.parametrize('largest', [None, 0])
    def test_but_the_smallest_communities_still_short_circuit(self, app, largest):
        """The early return comes before the check for a missing average."""
        assert scale_with(1, largest) == 4


class TestTheInfluenceBands:
    """The influence is the subscriber count over the average. An average of 1000 makes every boundary an exact count.
    """

    LARGEST = 1000

    @pytest.mark.parametrize('count, expected', [
        (2, 4), (10, 4), (49, 4),
        (50, 3), (100, 3), (249, 3),
        (250, 2), (400, 2), (599, 2),
        (600, 1), (800, 1), (999, 1),
        (1000, 0), (1001, 0), (5000, 0),
    ])
    def test_each_band_and_its_boundary(self, app, count, expected):
        assert scale_with(count, self.LARGEST) == expected

    def test_the_first_two_bands_are_not_elif(self, app):
        """Each band returns before the next is tried, so a tiny community must not fall through to the second band's
        3.
        """
        assert scale_with(10, self.LARGEST) == 4

    def test_the_average_is_truncated_not_rounded(self, app):
        """The cached average is a float and truncating it moves every boundary. Two subscribers against 40.9 is a
        value where the two answers differ: truncated, 2/40 is not under 0.05; untruncated, 2/40.9 is.
        """
        assert 2 / 40 == 0.05 and 2 / 40.9 < 0.05
        assert scale_with(2, 40.9) == 3
        assert scale_with(2, 40) == 3


class TestTheBoostNeverGrowsWithSize:
    """Within one instance, a bigger community may never get a bigger boost than a smaller one."""

    @pytest.mark.parametrize('largest', [21, 40, 100, 1000, 10000])
    def test_over_a_sweep_of_sizes(self, app, largest):
        counts = [0, 1, 2, 3, 5, 10, 25, 50, 99, 100, 250, 500, 999, 1000, 5000]

        scales = [scale_with(c, largest) for c in counts]

        assert scales == sorted(scales, reverse=True), list(zip(counts, scales))

    @pytest.mark.parametrize('largest', [21, 100, 1000])
    def test_the_step_the_defect_put_between_one_and_two(self, app, largest):
        """One and two subscribers take different paths through the function, so this step is checked on its own."""
        assert scale_with(1, largest) >= scale_with(2, largest)

    def test_the_boost_stays_in_range(self, app):
        """The answer is added to the ranking, so a value outside the five steps would move posts by an arbitrary
        amount.
        """
        answers = {scale_with(c, largest)
                   for largest in [None, 0, 1, 20, 100, 1000]
                   for c in [0, 1, 2, 5, 25, 100, 1000, 5000]}

        assert answers <= {0, 1, 2, 3, 4}
