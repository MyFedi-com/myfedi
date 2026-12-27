"""Replays the committed fuzz inputs, so that a finding stays fixed; those of the routes targets are replayed by
tests/test_fuzz_routes_corpus.py. The fuzzing itself is random and runs on demand
(tests/README.md); nothing here imports atheris.

The cases come from tests.fuzz.targets.REGISTRY; tests/test_fuzz_registry.py fails a target that has no corpus. A
`needs_app` target runs inside the `app` fixture, which needs a test database; the others replay from a bare checkout. A
target with `budget_ms` also fails an input that takes longer than that, because for a regex that backtracks the slow
input is the finding. The time is CPU time, since wall-clock time also counts what the scheduler gives to other work.
"""

import contextlib
import gc
import pathlib
import time

import pytest

from app import db
from tests.conftest import _row_counts

from tests.fuzz.targets import REGISTRY, Target
from tests.fuzz.targets._target import REFERENCE_WORK_MS, hold_to_budget, machine_slowdown, reference_work

CORPUS_ROOT = pathlib.Path(__file__).parent / 'fuzz' / 'corpus'

# Inputs that break a property because the defect is real and its fix is deferred, as {case id: reason}. The xfail is
# strict, so a case whose defect gets fixed fails the run until its entry is deleted.
KNOWN_UNFIXED = {}

# Cases whose input makes a library warn while the property holds: Pillow reads past a corrupt EXIF block. The warning
# is asserted, so that a change in it is noticed here.
EXPECTED_WARNINGS = {
    'upload_decode/jpeg_exif_garbage': (UserWarning, 'Corrupt EXIF data'),
    'icon_banner_decode/icon_jpeg_exif_garbage': (UserWarning, 'Corrupt EXIF data'),
    'remote_thumbnail_decode/jpeg_exif_garbage': (UserWarning, 'Corrupt EXIF data'),
}


def corpus_cases():
    """One parameter for each corpus file. A list, because pytest 10 stops accepting a generator."""
    cases = []
    for name, target in REGISTRY.items():
        if target.own_replay:   # replayed by a test of its own (tests/test_fuzz_routes_corpus.py)
            continue
        directory = CORPUS_ROOT / name
        for path in sorted(directory.glob('*')):
            if path.is_file():
                case_id = f'{name}/{path.name}'
                marks = []
                if case_id in KNOWN_UNFIXED:
                    marks.append(pytest.mark.xfail(strict=True, reason=KNOWN_UNFIXED[case_id]))
                cases.append(pytest.param(target, path, id=case_id, marks=marks))
    return cases


def run_case(target, data: bytes, clock=time.thread_time, slowdown=machine_slowdown) -> None:
    """Runs one input through its target's check, then holds the check's CPU time to the budget.

    The check's own AssertionError comes first, so a broken property is not reported as a slow input. An input over its
    budget is judged again against the budget times machine_slowdown(), because CPU time grows too when other work slows
    the cores; a slower function is still caught.

    The cycle collector is off during the check: a full collection of a long-running worker's heap can cost more than
    the budget, and is not the input's doing. `clock` and `slowdown` are parameters so that the budget can be tested.
    """
    collecting = gc.isenabled()
    gc.disable()
    try:
        started = clock()
        target.check(data)
        elapsed_ms = (clock() - started) * 1000
    finally:
        if collecting:
            gc.enable()
    if target.budget_ms is not None:
        hold_to_budget(f'{target.name}: one input', elapsed_ms, target.budget_ms, slowdown)


@pytest.mark.parametrize('target,path', corpus_cases())
def test_corpus_input_still_satisfies_its_property(target, path, request):
    if target.needs_app:
        # Asked for only here, so that the other cases need no database.
        request.getfixturevalue('app')
        rows_before = _row_counts(db)
    expected = EXPECTED_WARNINGS.get(f'{target.name}/{path.name}')
    with pytest.warns(expected[0], match=expected[1]) if expected else contextlib.nullcontext():
        run_case(target, path.read_bytes())
    if target.needs_app:   # the suite-wide gate cannot see a fixture requested here, so the case checks itself
        db.session.rollback()
        rows_after = _row_counts(db)
        assert rows_after == rows_before, {name: count - rows_before.get(name, 0)
                                           for name, count in rows_after.items() if count != rows_before.get(name, 0)}


@pytest.mark.parametrize('case_id', sorted(EXPECTED_WARNINGS))
def test_every_case_expected_to_warn_is_present(case_id):
    """A deleted corpus file would silently take its expectation with it."""
    name, _, filename = case_id.partition('/')
    assert (CORPUS_ROOT / name / filename).is_file(), f'{case_id} is named in EXPECTED_WARNINGS but no longer exists'


@pytest.mark.parametrize('case_id', sorted(KNOWN_UNFIXED))
def test_every_known_unfixed_case_is_present(case_id):
    """A deleted corpus file would silently take its xfail, and the record of the defect, with it. While KNOWN_UNFIXED
    is empty this is one skipped test.
    """
    name, _, filename = case_id.partition('/')
    assert (CORPUS_ROOT / name / filename).is_file(), (
        f'{case_id} is named in KNOWN_UNFIXED but no longer exists')


class TestRunCase:
    """run_case itself. If it never compared anything with budget_ms, every corpus case above would still pass."""

    @staticmethod
    def _target(check, budget_ms=None, needs_app=False):
        return Target(name='fake', check=check, surface='sanitizers',
                      budget_ms=budget_ms, needs_app=needs_app)

    @staticmethod
    def _clock(*readings):
        """A clock that returns `readings`, in seconds, in order."""
        values = iter(readings)
        return lambda: next(values)

    def test_an_input_over_its_budget_fails(self):
        target = self._target(lambda data: None, budget_ms=50)
        with pytest.raises(AssertionError, match='took 51 ms, over its 50 ms budget'):
            run_case(target, b'x', clock=self._clock(10.0, 10.051), slowdown=lambda: 1.0)

    def test_an_input_over_its_budget_on_a_slowed_machine_is_held_to_the_scaled_budget(self):
        target = self._target(lambda data: None, budget_ms=2000)
        run_case(target, b'x', clock=self._clock(0.0, 2.9), slowdown=lambda: 1.5)
        with pytest.raises(AssertionError, match=r'took 3100 ms, over its 2000 ms budget \(3000 ms on this machine'):
            run_case(target, b'x', clock=self._clock(0.0, 3.1), slowdown=lambda: 1.5)

    def test_the_machine_is_measured_only_when_an_input_is_over_its_budget(self):
        def never():
            raise AssertionError('measured the machine for an input within its budget')
        run_case(self._target(lambda data: None, budget_ms=50), b'x', clock=self._clock(0.0, 0.05), slowdown=never)

    def test_the_slowdown_is_the_reference_work_against_its_nominal_time_and_never_below_one(self):
        nominal = REFERENCE_WORK_MS / 1000
        assert machine_slowdown(clock=self._clock(5.0, 5.0 + 2 * nominal)) == pytest.approx(2.0)
        assert machine_slowdown(clock=self._clock(5.0, 5.0 + nominal / 3)) == 1.0

    def test_the_reference_work_takes_about_its_nominal_time_on_an_idle_machine(self):
        """REFERENCE_WORK_MS is a measurement, to be made again if the reference work changes. The check is loose
        because the suite may share the machine.
        """
        started = time.thread_time()
        reference_work()
        elapsed_ms = (time.thread_time() - started) * 1000
        assert REFERENCE_WORK_MS / 10 < elapsed_ms < REFERENCE_WORK_MS * 10

    def test_an_input_exactly_at_its_budget_passes(self):
        target = self._target(lambda data: None, budget_ms=50)
        run_case(target, b'x', clock=self._clock(0.0, 0.05))

    def test_an_untimed_target_is_never_held_to_a_budget(self):
        target = self._target(lambda data: None, budget_ms=None)
        run_case(target, b'x', clock=self._clock(0.0, 3600.0))

    def test_a_property_break_is_reported_as_itself_not_as_slowness(self):
        def breaks(data):
            raise AssertionError('property broke')
        target = self._target(breaks, budget_ms=1)
        with pytest.raises(AssertionError, match='property broke'):
            run_case(target, b'x', clock=self._clock(0.0, 99.0), slowdown=lambda: 1.0)

    def test_time_the_check_spends_waiting_is_not_held_against_its_budget(self):
        run_case(self._target(lambda data: time.sleep(0.2), budget_ms=50), b'x')

    def test_cpu_time_the_check_spends_is_held_against_its_budget(self):
        def spin(data):
            started = time.thread_time()
            while time.thread_time() - started < 0.1:
                pass
        with pytest.raises(AssertionError, match='over its 50 ms budget'):
            run_case(self._target(spin, budget_ms=50), b'x', slowdown=lambda: 1.0)

    def test_the_cycle_collector_never_runs_inside_the_timed_check(self):
        """A collection spends its time on other tests' objects. The collector must be back on afterwards, even when the
        check fails.
        """
        seen = []
        run_case(self._target(lambda data: seen.append(gc.isenabled()), budget_ms=50), b'x')
        assert seen == [False]
        assert gc.isenabled()

        def breaks(data):
            raise AssertionError('property broke')
        with pytest.raises(AssertionError, match='property broke'):
            run_case(self._target(breaks, budget_ms=50), b'x')
        assert gc.isenabled()

    def test_the_check_receives_the_bytes_unchanged(self):
        seen = []
        run_case(self._target(seen.append), b'\x00\xff')
        assert seen == [b'\x00\xff']

    def test_a_needs_app_case_runs_inside_an_app_context(self, request, tmp_path):
        from flask import has_app_context

        contexts = []
        target = self._target(lambda data: contexts.append(has_app_context()), needs_app=True)
        path = tmp_path / 'seed'
        path.write_bytes(b'x')
        test_corpus_input_still_satisfies_its_property(target, path, request)
        assert contexts == [True]


class TestDeepLdRefusalBudget:
    """The `signatures` target times the refusal of a too-deep document itself. It uses the same rule as run_case: CPU
    time, scaled by machine_slowdown() once over the budget.
    """

    @staticmethod
    def _deep_document():
        from app.activitypub.signature import LD_MAX_NESTING_DEPTH
        nested = 'x'
        for _ in range(LD_MAX_NESTING_DEPTH + 5):
            nested = [nested]
        return {'@context': 'https://www.w3.org/ns/activitystreams', 'type': 'Note', 'content': nested}

    def test_over_the_budget_on_a_slowed_machine_is_held_to_the_scaled_budget(self, app):
        from tests.fuzz.targets.signatures import _DEEP_REFUSAL_MS, _check_deep_ld_refused
        over = (_DEEP_REFUSAL_MS * 1.4) / 1000
        _check_deep_ld_refused(self._deep_document(), clock=TestRunCase._clock(0.0, over), slowdown=lambda: 1.5)
        too_slow = (_DEEP_REFUSAL_MS * 1.6) / 1000
        with pytest.raises(AssertionError, match='refusing a too-deep document took'):
            _check_deep_ld_refused(self._deep_document(), clock=TestRunCase._clock(0.0, too_slow), slowdown=lambda: 1.5)

    def test_within_the_budget_the_machine_is_not_measured(self, app):
        from tests.fuzz.targets.signatures import _check_deep_ld_refused

        def never():
            raise AssertionError('measured the machine for a refusal within its budget')
        _check_deep_ld_refused(self._deep_document(), clock=TestRunCase._clock(0.0, 0.001), slowdown=never)
