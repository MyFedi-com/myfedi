"""The small number, date, text and list helpers in app/utils.py."""
from datetime import datetime

import pytest

from app.utils import (days_to_add_for_next_month, expand_hex_color, human_filesize,
                       intlist_to_strlist, paginate_post_ids, sha256_digest,
                       shorten_number, wilson_confidence_lower_bound)


class TestWilsonConfidenceLowerBound:
    """wilson_confidence_lower_bound, the ranking score of up and down votes."""

    def test_no_votes_scores_zero(self):
        assert wilson_confidence_lower_bound(0, 0) == 0.0

    def test_none_is_treated_as_zero(self):
        assert wilson_confidence_lower_bound(None, None) == 0.0

    def test_negative_counts_are_clamped_not_propagated(self):
        assert wilson_confidence_lower_bound(-5, -5) == 0.0
        assert wilson_confidence_lower_bound(-5, 10) == wilson_confidence_lower_bound(0, 10)

    def test_more_upvotes_scores_higher(self):
        assert wilson_confidence_lower_bound(100, 0) > wilson_confidence_lower_bound(10, 0)

    def test_confidence_grows_with_sample_size(self):
        """Ten of ten is a stronger claim than one of one, at the same ratio."""
        assert wilson_confidence_lower_bound(10, 0) > wilson_confidence_lower_bound(1, 0)

    def test_result_is_a_probability(self):
        for ups, downs in [(1, 0), (0, 1), (5, 5), (99, 1)]:
            assert 0.0 <= wilson_confidence_lower_bound(ups, downs) <= 1.0


class TestDaysToAddForNextMonth:
    """days_to_add_for_next_month, with the ends of short months."""

    def test_mid_month_is_the_month_length(self):
        assert days_to_add_for_next_month(datetime(2026, 1, 15)) == 31

    def test_december_rolls_over_to_january(self):
        assert days_to_add_for_next_month(datetime(2026, 12, 15)) == 31

    def test_the_31st_backtracks_to_the_last_valid_day(self):
        """31 January has no 31 February to land on, so the day steps back to the 28th."""
        assert days_to_add_for_next_month(datetime(2026, 1, 31)) == 28

    def test_the_31st_backtracks_to_february_29_in_a_leap_year(self):
        assert days_to_add_for_next_month(datetime(2028, 1, 31)) == 29

    def test_the_31st_reaches_a_31_day_month_intact(self):
        assert days_to_add_for_next_month(datetime(2026, 3, 31)) == 30


class TestHumanFilesize:
    """human_filesize."""

    def test_zero(self):
        assert human_filesize(0) == '0 B'

    def test_bytes_below_one_kilobyte(self):
        assert human_filesize(1023) == '1023.0 B'

    def test_exactly_one_kilobyte(self):
        assert human_filesize(1024) == '1.0 KB'

    def test_each_unit_step(self):
        assert human_filesize(1024 ** 2) == '1.0 MB'
        assert human_filesize(1024 ** 3) == '1.0 GB'
        assert human_filesize(1024 ** 4) == '1.0 TB'
        assert human_filesize(1024 ** 5) == '1.0 PB'

    def test_beyond_the_largest_unit_stays_in_petabytes(self):
        """Petabytes are the largest unit; the loop must not run past the list of units."""
        assert human_filesize(1024 ** 6) == '1024.0 PB'


class TestShortenNumber:
    """shorten_number."""

    def test_below_one_thousand_is_unchanged(self):
        assert shorten_number(999) == '999'

    def test_thousands(self):
        assert shorten_number(1000) == '1.0k'

    def test_millions(self):
        assert shorten_number(1_500_000) == '1.5M'


class TestPaginatePostIds:
    """paginate_post_ids."""

    def test_first_page(self):
        assert paginate_post_ids([1, 2, 3, 4, 5, 6, 7], 0, 3) == [1, 2, 3]

    def test_second_page(self):
        assert paginate_post_ids([1, 2, 3, 4, 5, 6, 7], 1, 3) == [4, 5, 6]

    def test_page_past_the_end_is_empty(self):
        assert paginate_post_ids([1, 2, 3], 9, 3) == []


class TestSha256Digest:
    """sha256_digest."""

    def test_known_digest_of_the_empty_string(self):
        assert sha256_digest('') == (
            'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855')

    def test_non_ascii_is_encoded_as_utf8(self):
        assert len(sha256_digest('café')) == 64


class TestIntlistToStrlist:
    """intlist_to_strlist."""

    def test_converts_each_element(self):
        assert intlist_to_strlist([1, 2, 3]) == ['1', '2', '3']

    def test_empty(self):
        assert intlist_to_strlist([]) == []


class TestExpandHexColor:
    """expand_hex_color."""

    def test_three_digit_shorthand_expands(self):
        assert expand_hex_color('#abc') == '#aabbcc'

    def test_case_is_preserved(self):
        assert expand_hex_color('#ABC') == '#AABBCC'
        assert expand_hex_color('#aB3') == '#aaBB33'

    @pytest.mark.parametrize('text', ['#ab', '#', '', '#abcd', '#abcdef', 'abc', 'abcd',
                                      '#ab!', '#a-c', '#ab ', ' #abc', '#абв', 'rebeccapurple',
                                      'var(--x)', '#12', '#1234567'])
    def test_anything_that_is_not_a_three_digit_hex_colour_is_returned_unchanged(self, text):
        """The value comes from an API client, and the callers check only its length. Bad input comes back as it was: a
        wrong expansion ('abcd' to '#bbccdd') would hide the mistake, and an exception would be a 500.
        """
        assert expand_hex_color(text) == text

    def test_a_six_digit_colour_is_left_alone(self):
        assert expand_hex_color('#DEDDDA') == '#DEDDDA'
