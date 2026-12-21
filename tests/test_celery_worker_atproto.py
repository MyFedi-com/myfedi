"""The workers register the ATProto tasks (spec 2026-11-23-atproto-federation-design.md §4). No blueprint imports
app.atproto.ingest, so a worker that did not import it itself answered every Jetstream event with `Received
unregistered task of type 'app.atproto.ingest.event_task'` (the harness's first P3 run): each module whose tasks only
a consumer or a schedule sends is named in both worker entry points."""
import ast
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TASK_MODULES = {'app.atproto.actors', 'app.atproto.identity', 'app.atproto.ingest', 'app.atproto.notify',
                'app.connections.bluesky_hosted'}


def imported(path: Path) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.ImportFrom) and node.module:
            names.update(f'{node.module}.{alias.name}' for alias in node.names)
        elif isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
    return names


@pytest.mark.parametrize('entry', ['celery_worker_docker.py', 'celery_worker.default.py'])
def test_each_worker_imports_the_atproto_task_modules(entry):
    assert TASK_MODULES <= imported(ROOT / entry)


def test_a_web_process_can_queue_the_backfill():
    """actors.followed queues it by name from a web request, and app.atproto.ingest imports actors: nothing else in a web
    process imports it, so `app` does. Read in a fresh interpreter, as this one has imported everything."""
    code = "import app; print('app.atproto.actors.backfill_task' in app.celery.tasks)"
    done = subprocess.run([sys.executable, '-c', code], cwd=ROOT,  # noqa: S603 - the fixed code above, no shell
                          capture_output=True, text=True, check=True)
    assert done.stdout.split()[-1] == 'True'


def test_their_tasks_are_registered_once_imported(app):
    from app import celery
    from app.atproto import actors, identity, ingest, notify   # noqa: F401
    from app.connections import bluesky_hosted   # noqa: F401
    for name in ('app.atproto.ingest.event_task', 'app.atproto.actors.backfill_task', 'app.atproto.actors.refresh_task',
                 'app.connections.bluesky_hosted.profile_task', 'app.connections.bluesky_hosted.daily_task',
                 'app.atproto.identity.sync_task', 'app.atproto.notify.poll_task'):
        assert name in celery.tasks
