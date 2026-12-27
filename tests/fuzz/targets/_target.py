"""The record every fuzz target is registered as, and the load calibration its time budget is held to.

It is not in the package's __init__, because __init__ imports the surface modules and they import this. The leading
underscore keeps it out of the registry gate's sweep for modules without TARGETS.
"""

import re
import time
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class Target:
    """One libFuzzer target and the property check it drives.

    name       -- the corpus directory under tests/fuzz/corpus/, and the name run_campaign and smoke take.
    check      -- takes the raw input bytes and raises AssertionError on a property break. No atheris in it.
    surface    -- key into tests.fuzz.surfaces.SURFACES.
    budget_ms  -- per-input CPU-time budget the corpus replay enforces, or None for untimed. Set about ten times the
                  slowest committed seed. The campaign derives a default libFuzzer -timeout from it.
    needs_app  -- the check runs inside a Flask app context, but may still not touch the database.
    own_replay -- the corpus is replayed by a test of its own: the route targets need a seeded database
                  (tests/test_fuzz_routes_corpus.py).
    """
    name: str
    check: Callable[[bytes], None]
    surface: str
    budget_ms: int | None
    needs_app: bool
    own_replay: bool = False


def reference_work() -> int:
    """A fixed piece of CPU-bound Python whose time says how fast this machine is running now."""
    words = [str(i * 7919 % 100003) for i in range(80_000)]
    return len(re.findall(r'[0-9]+7', ' '.join(sorted(words))))


# reference_work's CPU time in the idle test container on the machine every budget_ms was measured on.
REFERENCE_WORK_MS = 44


def machine_slowdown(clock=time.thread_time) -> float:
    """How many times slower than nominal this machine runs now, and never below 1."""
    started = clock()
    reference_work()
    return max(1.0, (clock() - started) * 1000 / REFERENCE_WORK_MS)


def hold_to_budget(what: str, elapsed_ms: float, budget_ms: float, slowdown=machine_slowdown) -> None:
    """Fail when `what` took more CPU time than `budget_ms`, scaled by how slow the machine is now.

    CPU time leaves out time the scheduler gave to other work. It is scaled because it still grows when a busy
    machine clocks down or shares its cores. The machine is measured only when the bare budget is exceeded.
    """
    if elapsed_ms > budget_ms:
        factor = slowdown()
        assert elapsed_ms <= budget_ms * factor, (
            f'{what} took {elapsed_ms:.0f} ms, over its {budget_ms} ms budget '
            f'({budget_ms * factor:.0f} ms on this machine now, {factor:.2f} times slower than nominal)')
