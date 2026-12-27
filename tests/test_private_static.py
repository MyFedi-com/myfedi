"""Each xdist worker's own copy of the served static files (tests/private_static.py): what is copied, when it is on, and
that a write in the copy stays in its process.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests import private_static

NAMESPACE = ['/usr/bin/unshare', '--user', '--map-root-user', '--mount']


def a_tree(root):
    """A small static tree with uploads and temporary files that an earlier run left in it."""
    for path in ('css/site.css', 'media/posts/ab/left.png', 'tmp/left.txt', 'posts/left.png', 'js/media/kept.js'):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(path)
    os.utime(root / 'css/site.css', (1000, 1000))
    return root


def test_the_copy_leaves_out_what_earlier_runs_left(tmp_path):
    static, copy = a_tree(tmp_path / 'static'), tmp_path / 'copy'
    private_static.copy_static(str(static), str(copy))
    assert sorted(str(path.relative_to(copy)) for path in copy.rglob('*') if path.is_file()) == \
        ['css/site.css', 'js/media/kept.js']
    assert all((copy / name).is_dir() for name in private_static.UNTRACKED)
    assert (copy / 'css/site.css').stat().st_mtime == 1000   # static URLs are versioned by it


@pytest.mark.parametrize('value, enabled', [('1', True), ('', False), (None, False)])
def test_it_is_on_only_when_the_run_says_so(monkeypatch, value, enabled):
    monkeypatch.delenv(private_static.ENVIRONMENT_FLAG, raising=False)
    if value is not None:
        monkeypatch.setenv(private_static.ENVIRONMENT_FLAG, value)
    assert private_static.enabled() is enabled


def test_a_write_in_the_private_copy_is_seen_by_its_process_alone(tmp_path):
    probe = [*NAMESPACE, '/usr/bin/mount', '-t', 'tmpfs', 'tmpfs', '/mnt']
    if subprocess.run(probe, capture_output=True).returncode:  # noqa: S603 - fixed command
        pytest.skip('this host gives no user namespace')
    static = a_tree(tmp_path / 'static')
    script = ('import pathlib, subprocess, sys\n'
              'from tests.private_static import mount_private_copy\n'
              'static = pathlib.Path(sys.argv[1])\n'
              'mount_private_copy(str(static))\n'
              '(static / "media" / "new.png").write_text("x")\n'
              '(static / "css" / "site.css").unlink()\n'
              'print(subprocess.run(["ls", str(static / "media")], capture_output=True, text=True).stdout)\n')
    command = [*NAMESPACE, sys.executable, '-c', script, str(static)]
    result = subprocess.run(command, capture_output=True, text=True,  # noqa: S603 - the script above, on tmp_path
                            cwd=Path(__file__).resolve().parent.parent)
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ['new.png']   # a process it starts sees the same copy
    assert (static / 'css/site.css').exists() and not (static / 'media/new.png').exists()
