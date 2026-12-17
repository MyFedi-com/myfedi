"""Replays every committed fuzz input deterministically.

The campaign itself is nondeterministic and runs on demand (see tests/README.md).
This file is what keeps a finding fixed: an input that once broke a property is
committed here and checked on every run, forever.

Nothing here imports atheris. The property checks in tests/fuzz/targets/ are
plain functions, so the corpus replays inside the ordinary suite -- fast,
deterministic, and without the fuzzer's tracing fighting coverage.py's.

Driven by tests.fuzz.targets.REGISTRY: every registered target's corpus is
replayed, and a target registered without a corpus fails tests/test_fuzz_registry.py
rather than silently replaying nothing here. Two Target fields change how a case
runs:

* needs_app -- the case runs inside the suite's own `app` fixture (an app built
  from TestConfig with its context pushed). That fixture skips when
  TEST_DATABASE_URL is unset, so those cases need ./scripts/run_tests.sh; the
  sanitizer targets do not, and still replay from a bare checkout.
* budget_ms -- the case also fails if one input takes longer than that, in CPU
  time of the thread running it (time.thread_time). This is the ReDoS gate: a
  slow input is the finding, so it has to fail the deterministic suite, not only
  a campaign. CPU time, not wall-clock: a backtracking regex or a quadratic
  parser is CPU-bound, while wall-clock also counts the time the scheduler gives
  the CPU to other work. Measured 2026-10-14 in the test container, the slowest
  seed (markdown_to_html/pump_image_links, budget 2000 ms) took 0.60 s alone,
  0.62 s under --cov (coverage's default sys.monitoring core; 0.96 s with
  COVERAGE_CORE=ctrace), and 1.2-1.3 s wall-clock but 0.82-0.84 s CPU beside 64
  busy processes on 32 hardware threads. CPU time still grows when the machine
  slows (2047 ms in a full parallel suite run), so an input over its budget is
  held to the budget times how much slower than nominal the machine runs a
  fixed reference workload at that moment (machine_slowdown); see run_case.
  With markdown_to_html's rewrites switched off, nine of its twelve rewritten
  pump seeds take 2.5-11 s of CPU, so the budget still catches their return.

The production change that would make these tests fail: any edit to a function
listed in tests/fuzz/surfaces.py that breaks the property its target asserts --
for the sanitizer surface, letting script markup, an event-handler attribute, a
javascript:/vbscript: URL in an anchor's href, or an entity declaration through
app.utils.allowlist_html or app.utils.sanitize_svg_bytes, or making
app.utils.is_valid_xml_utf8's character table disagree with XML 1.0 -- or that
makes a budgeted target's input exceed its budget.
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

# Inputs that break a property because the DEFECT IS REAL AND UNFIXED. Findings
# are fixed (TDD, one commit per defect; see tests/README.md "Fuzzing"), so an
# entry belongs here only when the project owner has deferred the fix.
#
# strict=True on purpose: when a defect is fixed its cases XPASS and fail the
# run, which is the signal to delete the entry rather than let a stale xfail hide
# a later regression.
#
# EMPTY, deliberately. It held six entries covering two defects, both of which
# the project owner authorised and which are now fixed in app/utils.py:
#
#   * the javascript:-URL bypass (javascript_url_leading_space,
#     javascript_url_leading_tab_entity, javascript_url_newline_in_scheme).
#     allowlist_html decided the scheme with furl(href).scheme, and furl does not
#     apply the WHATWG normalisation a browser applies before reading a scheme.
#     It now calls app.utils.has_unsafe_url_scheme, which does.
#   * IndexError out of escape_non_html_brackets on '</>' (empty_closing_tag,
#     empty_closing_tag_with_space, empty_closing_tag_indexerror_as_found).
#
# Their corpus files are still here and still replayed on every run -- they are
# now regression pins that PASS, which is exactly what a fixed finding should
# become. The strict xfails XPASSed the moment the fix landed, which is what
# prompted deleting these entries rather than relaxing them.
KNOWN_UNFIXED = {}

# Cases whose input makes a library warn on the way to the property holding: a corrupt EXIF block, which Pillow
# reads past. The warning is asserted, so a library that stops warning, or a case that starts warning, is noticed
# here rather than in the run's warning count.
EXPECTED_WARNINGS = {
    'upload_decode/jpeg_exif_garbage': (UserWarning, 'Corrupt EXIF data'),
    'icon_banner_decode/icon_jpeg_exif_garbage': (UserWarning, 'Corrupt EXIF data'),
    'remote_thumbnail_decode/jpeg_exif_garbage': (UserWarning, 'Corrupt EXIF data'),
}


def corpus_cases():
    """A list, not a generator: pytest 10 will stop accepting the latter."""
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
    """Push one input through its target's check, then hold it to the budget.

    The check runs first and its AssertionError propagates untouched, so a
    property break is reported as itself and not as a slow input. The budget is
    the thread's CPU time around the check alone: reading the file is outside it.

    An input over its budget is held to the budget times machine_slowdown(),
    measured then and only then. CPU time still grows when the machine slows:
    beside other busy processes the cores clock down and share their units
    (SMT), and in a full parallel suite run pump_image_links took 2047 ms of CPU
    against its 0.60 s alone. reference_work slows by the same factor (its ratio
    to the pump stayed 6.3-6.8, idle and beside 64 busy processes), so the
    scaled budget allows for the machine, not for a slower function: a
    regression is as many times slower than reference_work on any machine.

    The cycle collector is off while the check runs: a gen-2 pass over a
    long-running worker's heap costs hundreds of ms of CPU (619 ms for 8.4 M
    objects), which is no input's doing, and fell inside c2pa_inspect/avif
    once its place in the run moved.

    `clock` and `slowdown` are parameters only so the budget assertion can be
    tested without a genuinely slow check or machine.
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
        # The session `app` fixture pushes its app context for the whole
        # session, so requesting it is all a needs_app case has to do. It is
        # requested only here, so the sanitizer cases do not need a database.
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
    """As for KNOWN_UNFIXED below: a deleted corpus file would take its expectation with it, silently."""
    name, _, filename = case_id.partition('/')
    assert (CORPUS_ROOT / name / filename).is_file(), f'{case_id} is named in EXPECTED_WARNINGS but no longer exists'


@pytest.mark.parametrize('case_id', sorted(KNOWN_UNFIXED))
def test_every_known_unfixed_case_is_present(case_id):
    """A strict xfail only reports a fix if the file it names still exists.

    Delete the corpus file and the parametrize id disappears with it, taking the
    xfail and its report of the defect along -- silently. This asserts the
    pairing so the reminder cannot be removed by accident.

    While KNOWN_UNFIXED is empty this collects as a single test skipped with
    "got empty parameter set", which is the honest report: there is nothing
    pinned as unfixed, and the guard is here for the next finding."""
    name, _, filename = case_id.partition('/')
    assert (CORPUS_ROOT / name / filename).is_file(), (
        f'{case_id} is named in KNOWN_UNFIXED but no longer exists')


class TestRunCase:
    """The budget and needs_app paths, which no target exercised when they were
    written: the sanitizer targets are untimed and need no app. Without these, a
    run_case that never compared against budget_ms would pass every corpus case
    above and the ReDoS gate would be a gate in name only."""

    @staticmethod
    def _target(check, budget_ms=None, needs_app=False):
        return Target(name='fake', check=check, surface='sanitizers',
                      budget_ms=budget_ms, needs_app=needs_app)

    @staticmethod
    def _clock(*readings):
        """A perf_counter stand-in returning `readings`, in seconds, in order."""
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
        """REFERENCE_WORK_MS is a measurement: re-measure it if the reference work changes. A loose check, since
        the suite may share the machine; it catches a reference that is now ten times lighter or heavier."""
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
        """The budget is the check's CPU time: wall-clock time also counted every moment the scheduler gave the
        CPU to other work, so the pump seeds failed under coverage beside other test files and campaigns."""
        run_case(self._target(lambda data: time.sleep(0.2), budget_ms=50), b'x')

    def test_cpu_time_the_check_spends_is_held_against_its_budget(self):
        def spin(data):
            started = time.thread_time()
            while time.thread_time() - started < 0.1:
                pass
        with pytest.raises(AssertionError, match='over its 50 ms budget'):
            run_case(self._target(spin, budget_ms=50), b'x', slowdown=lambda: 1.0)

    def test_the_cycle_collector_never_runs_inside_the_timed_check(self):
        """A full collection of a long-running worker's heap (8.4 M objects) took 619 ms of CPU, and a gen-2 pass
        that fell inside c2pa_inspect/avif charged it 752 ms against its 50 ms budget. That is the interpreter's
        time spent on other tests' objects, not the check's."""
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
    """signatures' _check_deep_ld_refused timed the refusal by wall-clock against a fixed 0.5 s, so a loaded machine
    failed it with nothing slower in the code. It is held as run_case holds a replay: CPU time, and over the budget,
    the budget times machine_slowdown() -- the same helper, in tests/fuzz/targets/_target.py."""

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
