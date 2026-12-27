"""An xdist worker's way out: no garbage collection once its tests are done.

A worker tells the controller it has finished at the end of `pytest_sessionfinish`. The controller then gives it 5
seconds (execnet's `_terminate_execution`) before it sends a SIGINT. A worker that ran a few dozen modules holds
millions of objects, and full collections of several seconds each could follow. The SIGINT then landed inside one, and
pytest printed a `PytestUnraisableExceptionWarning` with a KeyboardInterrupt and no test to blame. It could also cut
short what the worker still writes, such as tests/impact_recorder.py's record.

So before that message goes, everything alive is frozen and collection is switched off. The process is about to end, so
nothing needs collecting.
"""
import gc

import pytest


class QuietExit:
    """Registered only in an xdist worker (tests/conftest.py's pytest_configure)."""

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self):
        """`trylast` puts it after every other plugin's sessionfinish, which may still want collection, and still
        before xdist's wrapper sends `workerfinished`.
        """
        gc.disable()
        gc.freeze()
