"""The Celery workers of compose.yaml and compose.dev.yaml. Every queue that `CELERY_ROUTES` names must be consumed, and
`background` must never share a worker with `celery`: a burst of slow background work would hold every slot and leave
the instance's inbox waiting.
"""
import pathlib
import re

import pytest
import yaml

from config import Config

ROOT = pathlib.Path(__file__).resolve().parent.parent
ENTRYPOINT = ROOT / 'scripts' / 'entrypoint_celery.sh'


def _routed_queues():
    """Every queue named in `CELERY_ROUTES`, read from the source, and `celery`, the default one."""
    source = (ROOT / 'app' / '__init__.py').read_text()
    return set(re.findall(r"\{'queue': '([a-z_]+)'\}", source)) | {'celery'}


def _default(variable):
    """The value the entrypoint script uses when `variable` is not set."""
    match = re.search(r'\$\{' + variable + r':-([^}]+)\}', ENTRYPOINT.read_text())
    assert match, f'{variable} has no default in entrypoint_celery.sh'
    return match.group(1)


def _workers(compose_file):
    """The queues each Celery service of a compose file consumes, by service name."""
    services = yaml.safe_load((ROOT / compose_file).read_text())['services']
    workers = {}
    for name, service in services.items():
        if service.get('entrypoint') != './scripts/entrypoint_celery.sh':
            continue
        environment = service.get('environment') or {}
        queues = environment.get('CELERY_QUEUES', _default('CELERY_QUEUES'))
        workers[name] = set(queues.split(','))
    return workers


@pytest.mark.parametrize('compose_file', ['compose.yaml', 'compose.dev.yaml'])
def test_every_routed_queue_has_a_worker(compose_file):
    consumed = set().union(*_workers(compose_file).values())
    assert _routed_queues() <= consumed


@pytest.mark.parametrize('compose_file', ['compose.yaml', 'compose.dev.yaml'])
def test_background_work_never_shares_a_worker_with_the_inbox(compose_file):
    for name, queues in _workers(compose_file).items():
        assert not ('background' in queues and 'celery' in queues), name


def test_the_entrypoint_takes_its_queues_and_concurrency_from_the_environment():
    text = ENTRYPOINT.read_text()
    assert '--queues="${CELERY_QUEUES:-' in text and '--concurrency="${CELERY_CONCURRENCY:-' in text


def test_the_entrypoint_prefetches_one_task_and_recycles_children():
    """With one task per slot, a slow inbox task cannot hold a backlog behind it. Replacing a child after a bounded
    number of tasks bounds any memory leak.
    """
    text = ENTRYPOINT.read_text()
    assert '--prefetch-multiplier="${CELERY_PREFETCH_MULTIPLIER:-' in text
    assert '--max-tasks-per-child="${CELERY_MAX_TASKS_PER_CHILD:-' in text
    assert _default('CELERY_PREFETCH_MULTIPLIER') == '1'
    assert _default('CELERY_MAX_TASKS_PER_CHILD') == '1000'



@pytest.mark.parametrize('compose_file', ['compose.yaml', 'compose.dev.yaml'])
def test_video_copies_have_a_worker_of_their_own_with_as_many_slots_as_copies_made_at_once(compose_file):
    """A copy of another server's video holds a slot for its fetch and its transcode, up to about an hour, so two of
    them on the background worker would take every slot it has.
    """
    services = yaml.safe_load((ROOT / compose_file).read_text())['services']
    copying = [name for name, queues in _workers(compose_file).items() if 'video_copies' in queues]
    assert copying == ['celery_video_copies']
    environment = services['celery_video_copies']['environment']
    assert environment['CELERY_QUEUES'] == 'video_copies'
    assert int(environment['CELERY_CONCURRENCY']) == Config.VIDEO_COPY_AT_ONCE == 2
