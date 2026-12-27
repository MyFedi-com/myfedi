"""Compile the hash-locked requirement files the image installs from.

requirements.txt and requirements-test.txt state what the app and its tests need; the image installs from the locks
this writes, with `pip install --require-hashes --no-deps`, so a package whose published file changed fails the build,
and one the lock does not name is not installed.

    python tests/lock_requirements.py            # recompile after editing a requirements file (keeps versions)
    python tests/lock_requirements.py --upgrade  # take the newest release of everything (the periodic refresh)

It needs uv (https://docs.astral.sh/uv/) and the network. It resolves for the image's platform and Python (PLATFORM,
PYTHON below); the hashes cover every file of each chosen release, so an image for another architecture installs
from the same lock when the release has a wheel for it.

  requirements.lock       requirements.txt, and gunicorn (which the image runs and the app does not import)
  requirements-test.lock  requirements-test.txt, constrained to the versions in requirements.lock

Each lock's first line records the SHA-256 of what it was compiled from; tests/test_requirements_lock.py fails when
an input changed and its lock did not. A requirement from a VCS URL (feditest, pinned to a commit) cannot carry a
hash: it is left out of the test lock and installed from requirements-test.txt with --no-deps after it, so its own
dependencies still come from the lock.
"""
import hashlib
import os
import subprocess
import sys
import tempfile

PYTHON = '3.14'
# The image's platform (Debian's glibc). Not universal resolution: that can choose a release that has published only
# another platform's wheels, which the image cannot install.
PLATFORM = 'x86_64-manylinux_2_40'
STAMP = '# locked from {name} sha256:{digest} by tests/lock_requirements.py; do not edit by hand\n'
LOCKS = [
    # (lock, input, extra requirements, constraint)
    ('requirements.lock', 'requirements.txt', ['gunicorn'], None),
    ('requirements-test.lock', 'requirements-test.txt', [], 'requirements.lock'),
]


def digest(path):
    with open(path, 'rb') as f:
        return hashlib.sha256(f.read()).hexdigest()


def stamp_for(name):
    return STAMP.format(name=name, digest=digest(name))


def is_vcs(line):
    return ' @ git+' in line or line.startswith('git+')


def strip_vcs(text):
    """The compiled lock without VCS requirements (and the `# via` lines under them), which carry no hash."""
    out, skipping = [], False
    for line in text.splitlines(keepends=True):
        if line and not line[0].isspace() and not line.startswith('#'):
            skipping = is_vcs(line)
        if not skipping:
            out.append(line)
    return ''.join(out)


def compile_lock(lock, source, extra, constraint, upgrade):
    """Write `lock` from `source` and the `extra` requirement names, keeping the versions already locked unless
    `upgrade`."""
    with tempfile.NamedTemporaryFile('w', suffix='.in', delete=False) as extra_file:
        extra_file.write(''.join(f'{name}\n' for name in extra))
    try:
        command = ['uv', 'pip', 'compile', source, extra_file.name, '--generate-hashes', '--python-platform', PLATFORM,
                   '--python-version', PYTHON, '--no-header', '--quiet', '--output-file', lock]
        if constraint:
            command += ['--constraint', constraint]
        if upgrade:
            command.append('--upgrade')
        subprocess.run(command, check=True)  # noqa: S603 a fixed argument list, no shell
    finally:
        os.unlink(extra_file.name)
    with open(lock) as f:
        body = strip_vcs(f.read())
    with open(lock, 'w') as f:
        f.write(stamp_for(source) + body)


def main(argv):
    upgrade = '--upgrade' in argv
    os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    for lock, source, extra, constraint in LOCKS:
        compile_lock(lock, source, extra, constraint, upgrade)
        print(f'{lock}: compiled from {source}')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
