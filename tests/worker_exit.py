"""An xdist worker's way out: no garbage collection once its tests are done.

A worker tells the controller it has finished at the end of `pytest_sessionfinish`, and the controller then gives it 5
seconds (execnet's `_terminate_execution`) before it sends the worker a SIGINT. A worker that ran a few dozen modules
holds millions of objects, and what it still does after finishing (pytest's unconfigure, dropping what the session
held) set off full collections of 2 to 4 seconds each, two or three in a row: measured 2026-12-22, one worker spent
2.9 s and then 3.9 s. The SIGINT then came in the middle of a collection, inside a weakref callback, and pytest printed a
`PytestUnraisableExceptionWarning` with a KeyboardInterrupt and no test to blame. A SIGINT anywhere else in that window
could cut short what the worker still writes, such as tests/impact_recorder.py's record.

So before that message goes, everything alive is frozen and collection is switched off: the process is about to end,
and nothing it frees after this needs collecting before it does.
"""
import gc

import pytest


class QuietExit:
    """Registered only in an xdist worker (tests/conftest.py's pytest_configure)."""

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self):
        """`trylast`, after every other plugin's own sessionfinish, which may still want collection; still before
        xdist's wrapper sends `workerfinished`, which it does after all of them."""
        gc.disable()
        gc.freeze()
