"""The CI workflows' test-image plumbing.

When the repository was renamed, the checkout's directory took the new name, podman-compose named the image after it,
and `podman save "$TEST_IMAGE"` failed to find the image the workflow expected. GitHub's default shell (`bash -e`)
ignored the failure inside the pipe, so an empty archive was cached and every later job failed to load it. These tests
keep the image's name independent of the directory and make pipe failures fail the step.
"""
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parent.parent / '.github' / 'workflows'
IMAGE_WORKFLOWS = ['tests.yml', 'expensive-tests.yml']


def load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text())


@pytest.mark.parametrize('name', IMAGE_WORKFLOWS)
def test_the_image_name_does_not_depend_on_the_checkout_directory(name):
    env = load(name)['env']
    assert env['TEST_IMAGE'] == f"localhost/{env['COMPOSE_PROJECT_NAME']}_test-runner:latest"


@pytest.mark.parametrize('name', IMAGE_WORKFLOWS)
def test_a_failure_inside_a_pipe_fails_the_step(name):
    workflow = load(name)
    assert workflow['defaults']['run']['shell'] == 'bash'
    for job in workflow['jobs'].values():
        assert 'shell' not in job.get('defaults', {}).get('run', {})
        for step in job['steps']:
            assert step.get('shell', 'bash') == 'bash', step.get('name')


def test_the_image_is_saved_under_the_key_it_is_restored_from():
    keys = {step['with']['key'] for job in load('tests.yml')['jobs'].values() for step in job['steps']
            if step.get('uses', '').startswith(('actions/cache/restore@', 'actions/cache/save@'))}
    assert len(keys) == 1
    assert next(iter(keys)).startswith('test-image-v2-')
