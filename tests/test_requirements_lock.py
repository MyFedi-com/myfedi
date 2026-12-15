"""The hash-locked requirement files (tests/lock_requirements.py) are in step with what they were compiled from.

An edited requirements.txt or requirements-test.txt without a recompiled lock would leave the image installing the
old set; an upstream merge that changes either file therefore fails here until `python tests/lock_requirements.py`
is run and the locks committed.
"""
import re
from pathlib import Path

import pytest

from tests import lock_requirements as locker

ROOT = Path(__file__).resolve().parents[1]
PIN = re.compile(r'^([A-Za-z0-9._-]+)==([^\s;]+)(?: ; [^\\]+)? \\$')   # universal locks carry markers: `x==1 ; sys_platform == 'win32' \`


def entries(lock):
    """{name: (version, hash count)} of a lock, failing on any requirement line that is not `name==version` with
    hashes."""
    found, current = {}, None
    for line in (ROOT / lock).read_text().splitlines()[1:]:
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        if line.startswith('    --hash=sha256:'):
            assert current, f'{lock}: a hash before any requirement'
            found[current] = (found[current][0], found[current][1] + 1)
            continue
        match = PIN.match(line)
        assert match, f'{lock}: not a pinned, hashed requirement: {line!r}'
        current = match.group(1).lower()
        found[current] = (match.group(2), 0)
    return found


@pytest.mark.parametrize('lock, source', [(lock, source) for lock, source, _, _ in locker.LOCKS])
def test_each_lock_was_compiled_from_the_current_requirements(lock, source):
    first = (ROOT / lock).read_text().splitlines(keepends=True)[0]
    expected = locker.STAMP.format(name=source, digest=locker.digest(ROOT / source))
    assert first == expected, (f'{source} changed since {lock} was compiled: run `python tests/lock_requirements.py` '
                               'and commit both locks')


@pytest.mark.parametrize('lock', [lock for lock, _, _, _ in locker.LOCKS])
def test_every_requirement_is_pinned_and_hashed(lock):
    found = entries(lock)
    assert found
    assert all(count >= 1 for _, count in found.values()), [n for n, (_, c) in found.items() if not c]


def test_the_image_lock_has_gunicorn_and_the_test_lock_agrees_with_it():
    image, test = entries('requirements.lock'), entries('requirements-test.lock')
    assert 'gunicorn' in image
    shared = set(image) & set(test)
    assert shared and all(image[name][0] == test[name][0] for name in shared)


def test_no_vcs_requirement_is_in_a_lock():
    for lock, _, _, _ in locker.LOCKS:
        assert 'git+' not in '\n'.join(line for line in (ROOT / lock).read_text().splitlines()
                                       if not line.lstrip().startswith('#'))


def test_strip_vcs_drops_the_requirement_and_its_via_lines_only():
    text = ('a==1 \\\n    --hash=sha256:aa\n    # via x\n'
            'feditest @ git+https://example.org/f@abc\n    # via -r requirements-test.txt\n'
            'b==2 \\\n    --hash=sha256:bb\n')
    assert locker.strip_vcs(text) == 'a==1 \\\n    --hash=sha256:aa\n    # via x\nb==2 \\\n    --hash=sha256:bb\n'
