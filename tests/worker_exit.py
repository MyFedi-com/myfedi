"""An xdist worker's way out: no garbage collection once its tests are done.

A worker tells the controller it has finished at the end of `pytest_sessionfinish`. Once the controller closes the
connection, execnet gives the worker 5 seconds (`_terminate_execution`) and then sends it a SIGINT. A worker that ran
many modules holds very many objects, so slow full collections could follow. A SIGINT that lands inside one makes
pytest print a `PytestUnraisableExceptionWarning` with a KeyboardInterrupt and no test to blame. It could also cut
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
