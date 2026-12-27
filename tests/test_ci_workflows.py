"""The CI workflows' test-image plumbing.

podman-compose names an image after the checkout's directory unless told otherwise, and `podman save` then cannot find
the image the workflow expects. GitHub's default shell (`bash -e`) ignores such a failure inside a pipe, so an empty
archive would be cached and break every later job.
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
