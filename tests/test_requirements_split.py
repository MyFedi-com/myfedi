"""`requirements.txt` is the production install, and test dependencies are not in it.

A test dependency listed there would ship to production and have to install on every architecture PieFed runs on, and
atheris has no aarch64 wheel: on an ARM64 host pip builds it from source, which needs clang with libFuzzer, and the
whole install fails. The Dockerfile's `test` stage installs them instead, and compose.test.yaml builds that stage.
"""

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

# atheris is the one that breaks an install; the rest are here so the rule needs no case-by-case judgement
TEST_ONLY = ['pytest', 'pytest-cov', 'pytest-timeout', 'respx', 'moto', 'fakeredis', 'atheris']


def requirement_names(path):
    """The distribution names in a requirements file, lower-cased.

    Strips comments, extras (`Flask-Limiter[redis]`), version specifiers and
    environment markers, so `pytest-cov` and `pytest-cov==1.2` both read as
    `pytest-cov`.
    """
    names = []
    for line in (REPO_ROOT / path).read_text().splitlines():
        line = line.split('#', 1)[0].strip()
        if not line:
            continue
        name = line.split(';', 1)[0]
        for separator in ('[', '==', '>=', '<=', '~=', '!=', '>', '<', '='):
            name = name.split(separator, 1)[0]
        names.append(name.strip().lower())
    return names


def test_no_test_dependency_is_in_the_production_requirements():
    production = requirement_names('requirements.txt')
    leaked = [name for name in TEST_ONLY if name in production]
    assert not leaked, (
        f'{leaked} are test-only and requirements.txt is the production install '
        f'(Dockerfile:16, deploy.sh:9, INSTALL.md). atheris in particular has no '
        f'aarch64 wheel, so this breaks `pip install -r requirements.txt` on every '
        f'ARM64 host. Move them to requirements-test.txt.')


def test_the_test_requirements_file_carries_them_all():
    """The other half: deleting a test dependency altogether would pass the test above."""
    test_requirements = requirement_names('requirements-test.txt')
    missing = [name for name in TEST_ONLY if name not in test_requirements]
    assert not missing, (
        f'{missing} are missing from requirements-test.txt. The test container '
        f'installs only that file on top of requirements.txt, so the suite '
        f'cannot run without them.')


def test_the_dockerfile_installs_the_test_requirements_in_a_stage_of_its_own():
    dockerfile = (REPO_ROOT / 'Dockerfile').read_text()
    assert 'FROM builder AS test' in dockerfile, (
        'The test dependencies need a stage that `runtime` does not copy from.')
    assert 'requirements-test.txt' in dockerfile, (
        'Nothing installs requirements-test.txt, so the test container has no pytest.')

    stages = [line for line in dockerfile.splitlines() if line.startswith('FROM ')]
    assert stages[-1].endswith('AS runtime'), (
        f'The last FROM in the Dockerfile is {stages[-1]!r}. A `docker build` '
        f'with no --target builds it, so it must be the production image.')

    assert 'COPY --from=builder /venv /venv' in dockerfile, (
        'The runtime image must take /venv from `builder`. Copying it from '
        '`test` would put atheris and pytest into production.')


@pytest.mark.parametrize('stage, files, lock', [
    ('FROM python:3.14-slim AS builder', ['requirements.lock'], 'requirements.lock'),
    ('FROM builder AS test', ['requirements-test.lock', 'requirements-test.txt'], 'requirements-test.lock'),
])
def test_a_change_to_a_requirements_file_rebuilds_its_layer(stage, files, lock):
    """podman leaves the files a RUN --mount=source reads out of its cache key, so with a requirements file mounted an
    edit to it would reuse the old layer. A COPY puts the file's contents in the key. Each stage installs from its
    hash-locked file (tests/lock_requirements.py), hash-checked."""
    dockerfile = (REPO_ROOT / 'Dockerfile').read_text()
    body = dockerfile.split(stage, 1)[1].split('\nFROM ', 1)[0]
    copies = [line.split()[1:-1] for line in body.splitlines() if line.startswith('COPY ') and line.endswith(' /tmp/')]
    copies += [[line.split()[1]] for line in body.splitlines()
               if line.startswith('COPY ') and len(line.split()) == 3 and line.split()[2] == f'/tmp/{line.split()[1]}']  # noqa: S108 the Dockerfile's path, not a temp file this test makes
    copied = {name for group in copies for name in group}
    assert set(files) <= copied, f'{stage}: not COPYed into /tmp: {set(files) - copied}'
    assert f'pip install --require-hashes --no-deps -r /tmp/{lock}' in body
    assert not any(f'source={name}' in body for name in files)


def test_the_test_container_builds_the_test_stage():
    compose = (REPO_ROOT / 'compose.test.yaml').read_text()
    assert 'target: test' in compose, (
        'compose.test.yaml builds a stage without the test dependencies, so '
        'test-runner cannot collect the suite.')


def test_install_md_does_not_tell_anyone_to_freeze_over_the_production_file():
    """A freeze of a development venv writes every installed distribution into the file, putting the test dependencies
    straight back into the production install.
    """
    install_md = (REPO_ROOT / 'INSTALL.md').read_text()
    # Whole lines only: the prose names the command in backticks to say "do not run this".
    commands = [line.strip() for line in install_md.splitlines()]
    assert 'pip freeze > requirements.txt' not in commands, (
        'INSTALL.md documents `pip freeze > requirements.txt` as a command to '
        'run. That writes the test dependencies into the production install and '
        're-breaks `pip install -r requirements.txt` on ARM64.')
    assert 'requirements-test.txt' in install_md, (
        'INSTALL.md should say where a test dependency goes instead.')
