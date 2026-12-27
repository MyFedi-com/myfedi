"""`awaken_dormant_instance`, called for each instance a community's announce is about to go to. The first call for a
dormant one starts a wait, longer the more failures it had, and a call after the wait wakes it.

`start_trying_again` is when that wait ends, and waking must clear it. A value left over would end the next
wait at once, and the maintenance task would mark the instance gone forever, which it does five days after that time.
"""
from datetime import timedelta

import pytest

from app import db
from app.models import Instance, utcnow
from app.utils import awaken_dormant_instance
from tests.factories import make_instance


@pytest.fixture
def instance(app, db_session):
    i = make_instance('dorm.test')
    i.failures = 3
    i.dormant = False
    i.gone_forever = False
    i.start_trying_again = None
    db.session.commit()
    return i


def give_up_query_matches(instance):
    """The same filter as in the maintenance task that gives up on an instance."""
    five_days_ago = utcnow() - timedelta(days=5)
    return instance in db.session.query(Instance).filter(
        Instance.dormant == True,
        Instance.start_trying_again < five_days_ago).all()


class TestTheFirstDormancy:
    def test_a_dormant_instance_with_no_wait_gets_one(self, instance):
        instance.dormant = True
        db.session.commit()
        before = utcnow()

        awaken_dormant_instance(instance)

        assert instance.dormant is True, 'it must not wake on the same call'
        assert instance.start_trying_again > before

    @pytest.mark.parametrize('failures, seconds', [
        (2, 16), (3, 81), (5, 625), (10, 10000),
    ])
    def test_the_wait_is_the_failure_count_to_the_fourth(self, app, db_session,
                                                         failures, seconds):
        """Five seconds of room for the test's own running time, which still excludes any other exponent."""
        i = make_instance(f'dorm-{failures}.test')
        i.dormant = True
        i.gone_forever = False
        i.failures = failures
        i.start_trying_again = None
        db.session.commit()
        before = utcnow()

        awaken_dormant_instance(i)

        waited = (i.start_trying_again - before).total_seconds()
        assert seconds <= waited < seconds + 5, waited

    def test_an_unexpired_wait_leaves_it_dormant(self, instance):
        instance.dormant = True
        instance.start_trying_again = utcnow() + timedelta(hours=1)
        db.session.commit()

        awaken_dormant_instance(instance)

        assert instance.dormant is True

    def test_an_expired_wait_wakes_it(self, instance):
        instance.dormant = True
        instance.start_trying_again = utcnow() - timedelta(seconds=5)
        db.session.commit()

        awaken_dormant_instance(instance)

        assert instance.dormant is False


class TestWhatIsLeftAlone:
    def test_an_instance_that_is_gone_forever_is_not_woken(self, instance):
        instance.dormant = True
        instance.gone_forever = True
        instance.start_trying_again = utcnow() - timedelta(days=1)
        db.session.commit()

        awaken_dormant_instance(instance)

        assert instance.dormant is True and instance.gone_forever is True

    def test_an_instance_that_is_not_dormant_is_untouched(self, instance):
        instance.start_trying_again = None
        db.session.commit()

        awaken_dormant_instance(instance)

        assert instance.dormant is False
        assert instance.start_trying_again is None

    def test_none_is_accepted(self, app, db_session):
        """The caller may not have found an instance."""
        assert awaken_dormant_instance(None) is None


class TestWakingClearsTheWait:
    def test_the_wait_is_cleared_when_it_wakes(self, instance):
        instance.dormant = True
        instance.start_trying_again = utcnow() - timedelta(seconds=5)
        db.session.commit()

        awaken_dormant_instance(instance)

        assert instance.dormant is False
        assert instance.start_trying_again is None

    def test_a_second_dormancy_waits_again(self, instance):
        """`update_dormant_gone` sets `dormant` but no wait."""
        instance.dormant = True
        instance.start_trying_again = utcnow() - timedelta(seconds=5)
        db.session.commit()
        awaken_dormant_instance(instance)  # wakes, clearing the wait

        instance.failures = 3
        instance.update_dormant_gone()  # dormant again
        db.session.commit()
        assert instance.dormant is True

        awaken_dormant_instance(instance)

        assert instance.dormant is True, 'woken with no wait at all'
        assert instance.start_trying_again > utcnow()

    def test_the_wait_is_recomputed_from_the_current_failure_count(self, instance):
        instance.dormant = True
        db.session.commit()
        awaken_dormant_instance(instance)
        first_wait = instance.start_trying_again - utcnow()

        instance.start_trying_again = utcnow() - timedelta(seconds=5)
        db.session.commit()
        awaken_dormant_instance(instance)  # wakes
        instance.failures = 6
        instance.update_dormant_gone()
        db.session.commit()
        awaken_dormant_instance(instance)

        assert instance.start_trying_again - utcnow() > first_wait


class TestTheMaintenanceTasksGiveUpQuery:
    """Which instances the maintenance task marks as gone forever, after which nothing is delivered to them."""

    def test_a_freshly_dormant_instance_is_not_given_up_on(self, instance):
        """A wait left from an earlier dormancy would be more than five days old."""
        instance.dormant = True
        instance.start_trying_again = utcnow() - timedelta(seconds=5)
        db.session.commit()
        awaken_dormant_instance(instance)  # wakes, clearing the wait

        instance.failures = 3
        instance.update_dormant_gone()  # dormant again, no wait set
        db.session.commit()

        assert give_up_query_matches(instance) is False

    def test_an_instance_still_waiting_is_not_given_up_on(self, instance):
        instance.dormant = True
        db.session.commit()
        awaken_dormant_instance(instance)

        assert give_up_query_matches(instance) is False

    def test_an_instance_that_really_has_waited_five_days_is(self, instance):
        instance.dormant = True
        instance.start_trying_again = utcnow() - timedelta(days=6)
        db.session.commit()

        assert give_up_query_matches(instance) is True


class TestTheInvariant:
    """A wait is set only while the instance is dormant."""

    def test_over_a_full_lifecycle(self, instance):
        def holds():
            return instance.start_trying_again is None or instance.dormant

        assert holds()

        instance.failures = 3
        instance.update_dormant_gone()
        db.session.commit()
        assert holds(), 'dormant with no wait yet'

        awaken_dormant_instance(instance)
        assert holds(), 'dormant, now waiting'

        instance.start_trying_again = utcnow() - timedelta(seconds=1)
        db.session.commit()
        awaken_dormant_instance(instance)
        assert holds(), 'awake, so the wait must be gone'
        assert instance.dormant is False

        instance.failures = 5
        instance.update_dormant_gone()
        db.session.commit()
        assert holds(), 'dormant again, waiting recomputed on the next call'

        awaken_dormant_instance(instance)
        assert holds()
        assert instance.dormant is True

    def test_wake_clears_every_trace_of_the_dormancy(self, instance):
        instance.dormant = True
        instance.gone_forever = True
        instance.failures = 9
        instance.start_trying_again = utcnow() - timedelta(days=30)

        instance.wake()

        assert instance.online() is True
        assert instance.failures == 0
        assert instance.start_trying_again is None

    def test_a_wait_left_from_an_earlier_dormancy_does_not_survive_into_the_next(self, instance):
        """Rows stored before waking cleared the wait may still hold one, on an instance that is awake."""
        instance.start_trying_again = utcnow() - timedelta(days=30)
        db.session.commit()

        instance.update_dormant_gone()
        db.session.commit()

        assert instance.dormant is True
        assert give_up_query_matches(instance) is False
