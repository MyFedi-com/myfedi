"""`safe_order_by`, the guard between a query string and an ORDER BY: it refuses any column the caller did not name.

A refused or missing sort falls back to one fixed column. `allowed_fields` is a set, whose order differs between
processes, so an arbitrary element would sort the same page differently in each worker.
"""
import pytest
from sqlalchemy import asc, desc

from app.models import Community, Instance, User
from app.utils import safe_order_by

DIRECTORY_FIELDS = {'title', 'subscriptions_count', 'post_count',
                    'post_reply_count', 'last_active', 'created_at',
                    'active_weekly'}


def clause(*args, **kwargs):
    """The ORDER BY that `safe_order_by` returns, as SQL text."""
    return str(safe_order_by(*args, **kwargs))


class TestASortTheCallerAllowed:
    """One allowed column and one direction, ascending unless `desc` is asked for."""

    def test_ascending_is_the_default_direction(self, app):
        assert clause('title', Community, DIRECTORY_FIELDS) == \
            str(asc(Community.title))

    def test_descending_is_asked_for_by_name(self, app):
        assert clause('title desc', Community, DIRECTORY_FIELDS) == \
            str(desc(Community.title))

    def test_the_direction_is_read_in_any_case(self, app):
        assert clause('title DESC', Community, DIRECTORY_FIELDS) == \
            str(desc(Community.title))

    def test_surrounding_space_is_ignored(self, app):
        assert clause('  title  desc  ', Community, DIRECTORY_FIELDS) == \
            str(desc(Community.title))

    def test_a_direction_that_is_not_one_sorts_ascending(self, app):
        assert clause('title sideways', Community, DIRECTORY_FIELDS) == \
            str(asc(Community.title))

    def test_a_second_sort_column_is_not_supported(self, app):
        """The direction reads `desc,`, which is not `desc`, and the extra column is dropped."""
        assert clause('title desc, id desc', Community, DIRECTORY_FIELDS) == \
            str(asc(Community.title))


class TestASortTheCallerDidNotAllow:
    """Everything here must land on the default."""

    def test_a_column_the_model_has_but_the_caller_did_not_offer(self, app):
        """`password_hash` is a real column on `User`, which is why the allowed set exists."""
        allowed = {'user_name', 'banned', 'created', 'last_seen'}
        assert clause('password_hash desc', User, allowed) == \
            str(desc(User.banned))

    def test_a_column_nobody_has(self, app):
        assert clause('nonsense desc', Community, DIRECTORY_FIELDS) == \
            str(desc(Community.active_weekly))

    def test_something_that_is_not_a_column_name_at_all(self, app):
        assert clause('1; DROP TABLE community', Community,
                      DIRECTORY_FIELDS) == str(desc(Community.active_weekly))

    def test_an_empty_sort(self, app):
        """`/communities?sort_by=` sends one."""
        assert clause('', Community, DIRECTORY_FIELDS) == \
            str(desc(Community.active_weekly))

    def test_a_sort_that_is_only_space(self, app):
        assert clause('   ', Community, DIRECTORY_FIELDS) == \
            str(desc(Community.active_weekly))

    def test_no_sort_at_all(self, app):
        assert clause(None, Community, DIRECTORY_FIELDS) == \
            str(desc(Community.active_weekly))


class TestTheDefaultIsTheSameEveryTime:
    """The first allowed column in name order, whatever order the set has."""

    def test_it_does_not_depend_on_how_the_set_was_built(self, app):
        one = clause('nonsense', Community, {'title', 'post_count',
                                             'subscriptions_count'})
        two = clause('nonsense', Community, {'subscriptions_count',
                                             'post_count', 'title'})
        assert one == two

    def test_it_is_the_first_allowed_column_in_name_order(self, app):
        allowed = {'title', 'post_count', 'subscriptions_count'}
        assert clause('nonsense', Community, allowed) == \
            str(desc(Community.post_count))

    def test_every_call_site_agrees_with_itself(self, app):
        for model, allowed in (
                (Community, DIRECTORY_FIELDS),
                (User, {'user_name', 'banned', 'created', 'last_seen'}),
                (Instance, {'domain', 'software', 'version', 'last_seen'})):
            assert clause('nonsense', model, allowed) == \
                clause('nonsense', model, allowed)


class TestAnAllowedFieldTheModelDoesNotHave:
    """A name in the allowed set that the model lacks must not raise."""

    def test_it_is_skipped_rather_than_raised_on(self, app):
        allowed = {'average_rating', 'title'}
        assert clause('nonsense', Community, allowed) == \
            str(desc(Community.title))

    def test_asking_for_it_by_name_falls_back_too(self, app):
        allowed = {'average_rating', 'title'}
        assert clause('average_rating desc', Community, allowed) == \
            str(desc(Community.title))

    def test_a_set_of_nothing_the_model_has_falls_back_to_the_id(self, app):
        assert clause('nonsense', Community, {'average_rating'}) == \
            str(desc(Community.id))

    def test_an_empty_set_of_allowed_fields(self, app):
        assert clause('title', Community, set()) == str(desc(Community.id))


class TestTheDirectoryAsItIsConfigured:
    """The columns the community directory offers, checked against the model."""

    def test_every_field_it_offers_exists(self, app):
        missing = sorted(field for field in DIRECTORY_FIELDS
                         if not hasattr(Community, field))
        assert missing == []

    @pytest.mark.parametrize('field', sorted(DIRECTORY_FIELDS))
    def test_each_one_sorts_on_the_column_it_names(self, app, field):
        assert clause(f'{field} desc', Community, DIRECTORY_FIELDS) == \
            str(desc(getattr(Community, field)))
