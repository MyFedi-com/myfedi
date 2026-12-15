"""`requirements.txt` is the production install; test dependencies are not in it.

`Dockerfile:16`, `deploy.sh:9` and INSTALL.md all run
`pip install -r requirements.txt`, and the Dockerfile's `builder` stage -- the
one whose `/venv` is copied into `runtime` -- is where that happens. So anything
listed there ships to production and has to install on every architecture PieFed
runs on.

`atheris` does not. It publishes no aarch64 wheel, so on an ARM64 host pip falls
back to building atheris 3.0.0 from source, which needs clang with libFuzzer. On
a stock Debian/Ubuntu VPS that build fails and takes the entire install down with
it. The final whole-branch review measured this directly:

    pip download atheris --only-binary=:all: --platform manylinux_2_17_aarch64
      ERROR: Could not find a version that satisfies the requirement atheris
             (from versions: none)

These tests fail if a test dependency is put back into the production file, or
if the Dockerfile's `test` stage stops being what compose.test.yaml builds --
which would leave the test container unable to collect the suite.

SCOPE, stated because the obvious paraphrase of these tests would be false:
they assert what `requirements.txt` DECLARES, not what the production image
CONTAINS. `pytest` is in the production venv regardless, because `c2pa-python`
declares it as a runtime dependency (`pip show pytest` in the builder image:
`Required-by: c2pa-python`). That is pre-existing, upstream, pure Python and no
ARM64 risk, so it is left alone -- but "no test packages in production" is not
a claim this file makes or that anyone should make. The claim is narrower and
true: nothing PieFed lists for production is test-only, and nothing the
Dockerfile's `test` stage installs reaches `runtime`.
"""

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

# Names that must never appear in requirements.txt. atheris is the one that
# breaks an install; the rest are here so the rule is "test dependencies live in
# requirements-test.txt", with no case-by-case judgement to get wrong later.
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
    """The other half. Without this, "remove atheris" passes the test above by
    deleting the fuzzing infrastructure's only dependency."""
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

    # `runtime` must come last: a build with no --target builds the final stage,
    # and that has to stay the production image.
    stages = [line for line in dockerfile.splitlines() if line.startswith('FROM ')]
    assert stages[-1].endswith('AS runtime'), (
        f'The last FROM in the Dockerfile is {stages[-1]!r}. A `docker build` '
        f'with no --target builds it, so it must be the production image.')

    # ...and it must copy from `builder`, not from `test`.
    assert 'COPY --from=builder /venv /venv' in dockerfile, (
        'The runtime image must take /venv from `builder`. Copying it from '
        '`test` would put atheris and pytest into production.')


@pytest.mark.parametrize('stage, files, lock', [
    ('FROM python:3.14-slim AS builder', ['requirements.lock'], 'requirements.lock'),
    ('FROM builder AS test', ['requirements-test.lock', 'requirements-test.txt'], 'requirements-test.lock'),
])
def test_a_change_to_a_requirements_file_rebuilds_its_layer(stage, files, lock):
    """podman (.woodpecker.yaml builds the production image with it) leaves the files a RUN --mount=source reads out
    of its cache key, so with a requirements file mounted an edit to it reused the old layer: the pins changed and
    the image did not. A COPY puts the file's contents in the key, so the install after it runs again whenever the
    file changes. Each stage installs from its hash-locked file (tests/lock_requirements.py), hash-checked."""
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
    """`pip freeze > requirements.txt` regenerates the exact defect.

    A freeze of a development venv writes every installed distribution into the
    file, which puts atheris and the rest of the test dependencies straight back
    into the production install -- and re-breaks ARM64. INSTALL.md documented
    that command as the way to record dependencies, which would have quietly
    undone this fix the next time someone followed it.
    """
    install_md = (REPO_ROOT / 'INSTALL.md').read_text()
    # A stripped line that IS the command -- i.e. one inside a ```bash block.
    # The prose warning mentions the command in backticks to say "do not run
    # this", which is the opposite of documenting it, so an unanchored
    # substring test would fail on its own fix.
    commands = [line.strip() for line in install_md.splitlines()]
    assert 'pip freeze > requirements.txt' not in commands, (
        'INSTALL.md documents `pip freeze > requirements.txt` as a command to '
        'run. That writes the test dependencies into the production install and '
        're-breaks `pip install -r requirements.txt` on ARM64.')
    assert 'requirements-test.txt' in install_md, (
        'INSTALL.md should say where a test dependency goes instead.')
