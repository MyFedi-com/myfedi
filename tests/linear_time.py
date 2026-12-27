"""Linear-time checks that compare two input sizes instead of timing one run against a wall-clock budget.

A fixed budget flakes under machine load and coverage tracing, which slow a run by a factor that has nothing to do
with the code under test. Both runs of a ratio slow down together, and CPU time (not wall time) leaves out the waits
for a core that other processes cause.
"""
import time

# Below this (per call) the ratio would compare clock noise. A shorter run than TARGET is repeated until the batch
# reaches it.
FLOOR = 0.00001
TARGET = 0.002
MAX_LOOPS = 256
# A very short scan can read one ratio far too high, so it fails only when every attempt is over the bound. A quadratic
# scan is over it every time.
ATTEMPTS = 3


def timed(call):
    """CPU seconds the running thread spent in `call`. Wall time would also count its waits for a core."""
    started = time.thread_time()
    call()
    return time.thread_time() - started


def per_call(call, repeats=5):
    """CPU seconds of one `call`: the fastest of several runs, which drops a spike from garbage collection. A call that
    takes under TARGET is run in a batch."""
    loops = 1
    while loops < MAX_LOOPS and timed(lambda: [call() for _ in range(loops)]) < TARGET:
        loops *= 2
    return min(timed(lambda: [call() for _ in range(loops)]) for _ in range(repeats)) / loops


def grows_linearly(scan, make, small=20_000, factor=8, margin=3):
    """True if `scan` over `make(small * factor)` costs well under `factor` squared times `scan` over `make(small)`.

    `make(size)` builds an input of about `size` units. Linear work gives a ratio near `factor`, quadratic near `factor`
    squared; the bound is `margin` times `factor`. Short scans read well above `factor` on a busy machine, so keep
    `margin` generous and `factor` big enough that its square is still far over the bound."""
    little, big = make(small), make(small * factor)
    scan(little)   # warm caches and lazy imports before timing
    scan(big)
    return any(per_call(lambda: scan(big)) < max(per_call(lambda: scan(little)), FLOOR) * factor * margin
               for _ in range(ATTEMPTS))
