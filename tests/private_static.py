"""A copy of `app/static` for each xdist worker, at the same path.

App code writes uploads, image sizes and fetched lists under `app/static` by relative path, and Flask serves them from
there, so workers sharing that tree would see and delete each other's files. Here each worker mounts its own copy over
`app/static` in a mount namespace of its own, so nothing in app/ or the tests has to know.

A mount needs CAP_SYS_ADMIN. For a parallel run of the suite, scripts/run_tests.sh starts pytest under `unshare --user
--map-root-user --mount`, which gives it that inside a user namespace and nothing outside it, and sets ENVIRONMENT_FLAG.
Where the host forbids that, the flag is unset and the modules that touch the tree share one worker (tests/conftest.py
worker_group).
"""
import os
import shutil
import subprocess
import tempfile

ENVIRONMENT_FLAG = 'PYFEDI_PRIVATE_STATIC'
# What runs leave behind: a worker's copy starts with these empty, as a fresh checkout has them.
UNTRACKED = ('media', 'tmp', 'posts')


def enabled() -> bool:
    return os.environ.get(ENVIRONMENT_FLAG) == '1'


def copy_static(static: str, copy: str) -> None:
    """`static` without what earlier runs left in it, modification times kept (static URLs are versioned by them)."""
    def ignore(directory, names):
        return names if os.path.dirname(directory) == static and os.path.basename(directory) in UNTRACKED else []
    shutil.copytree(static, copy, symlinks=True, ignore=ignore, dirs_exist_ok=True)
    for name in UNTRACKED:
        os.makedirs(os.path.join(copy, name), exist_ok=True)


def mount_private_copy(static: str) -> None:
    """Give this process, and every thread and process it starts from here on, its own `static`. Call it before the
    worker runs any test. A failure raises: a worker that went on would share a tree others think is private."""
    os.unshare(os.CLONE_NEWNS)
    copy = tempfile.mkdtemp(prefix='worker_static_')
    # In memory, and gone with the namespace when the worker exits.
    subprocess.run(['/usr/bin/mount', '-t', 'tmpfs', 'tmpfs', copy], check=True)  # noqa: S603 - our own path
    copy_static(static, copy)
    subprocess.run(['/usr/bin/mount', '--bind', copy, static], check=True)  # noqa: S603 - fixed command, our own paths
