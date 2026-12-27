"""tests/worker_exit.py: an xdist worker collects no garbage once its tests are done, before it tells the controller."""
import gc
import os
import types
from unittest.mock import MagicMock

import pytest

from tests import conftest, private_static, worker_exit


@pytest.fixture
def collection_restored():
    """Turn garbage collection on again after a test that switched it off."""
    yield
    gc.unfreeze()
    gc.enable()


def test_finishing_freezes_everything_and_stops_collection(collection_restored):
    kept = [object() for _ in range(10)]   # alive now, so frozen rather than collected
    worker_exit.QuietExit().pytest_sessionfinish()
    assert not gc.isenabled()
    assert gc.get_freeze_count() >= len(kept)


def fake_config(worker: bool):
    """A pytest config of an xdist worker, or of the controller."""
    config = types.SimpleNamespace(pluginmanager=MagicMock(), invocation_params=types.SimpleNamespace(args=()),
                                   option=types.SimpleNamespace(dist='no'))
    if worker:
        config.workerinput = {}
    return config


def test_only_a_worker_registers_it(monkeypatch):
    monkeypatch.delenv(private_static.ENVIRONMENT_FLAG, raising=False)
    worker, controller = fake_config(True), fake_config(False)
    conftest.pytest_configure(worker)
    conftest.pytest_configure(controller)
    (plugin, name), _ = worker.pluginmanager.register.call_args
    assert isinstance(plugin, worker_exit.QuietExit) and name == 'worker-exit'
    controller.pluginmanager.register.assert_not_called()


def test_it_runs_before_xdist_says_the_worker_finished(request):
    """xdist sends `workerfinished` after its wrapper's yield, which pluggy runs after every plain hookimpl. Ours is
    trylast, so it is the last of those. The controller, and a run without workers, have none.
    """
    impls = request.config.hook.pytest_sessionfinish.get_hookimpls()
    ours = [impl for impl in impls if isinstance(impl.plugin, worker_exit.QuietExit)]
    if not os.environ.get('PYTEST_XDIST_WORKER'):
        assert ours == []
        return
    (impl,) = ours
    assert impl.trylast and not impl.hookwrapper and not impl.wrapper
    xdist = [each for each in impls if type(each.plugin).__name__ == 'WorkerInteractor']
    assert [each.hookwrapper or each.wrapper for each in xdist] == [True]
    plain = [each for each in impls if not (each.hookwrapper or each.wrapper)]
    assert plain[0] is impl   # the list puts trylast ones first, and pluggy calls it from the end
