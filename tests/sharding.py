"""Splitting the suite over several machines: `--shard=I/N` runs the I-th of N shares (1-based).

Every shard collects the whole suite and keeps only its share, so the shares are disjoint and together are the whole
suite, whatever else is selected (`-m serial` and the rest are applied to the same full collection in every shard).
A share is made of whole modules (tests.conftest.module_group), so a module's fixtures are still built once.

The groups are dealt out by weight, heaviest first, to the share with the least weight so far. A group's weight is
the seconds it took when last measured (tests/shard_times.json); a group with no measurement (a new module) weighs its
test count times the measured groups' seconds per test. Equal test counts gave shards of 7 to 15 minutes; equal
seconds keep them level. Ties go to the lowest share and equal weights are taken in name order, so every shard
computes the same split from the same file.

`--shard-times=FILE` records each group's seconds (setup, call and teardown of its tests) into FILE, adding to what is
there, so a run's parallel and serial phases add up. CI keeps each shard's file; `python -m tests.sharding merge
FILES...` writes them into tests/shard_times.json. Refresh it when the shards drift apart.
"""
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

import pytest

TIMES_FILE = Path(__file__).with_name('shard_times.json')
_seconds = None   # this process's recording for --shard-times: {group: seconds}, or None


def parse_shard(value: str | None) -> tuple[int, int] | None:
    """`I/N` as (I, N), with 1 <= I <= N; None for no value. Anything else is a usage error."""
    if value is None:
        return None
    index, slash, count = value.partition('/')
    if not (slash and index.isdigit() and count.isdigit()):
        raise pytest.UsageError(f'--shard wants I/N, such as 2/4, not {value!r}')
    index, count = int(index), int(count)
    if not 1 <= index <= count:
        raise pytest.UsageError(f'--shard {value}: I must be between 1 and N')
    return index, count


def read_times(path: Path = TIMES_FILE) -> dict[str, float]:
    """The recorded seconds per group; none when the file is missing or unreadable (the split falls back to counts)."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(group): float(seconds) for group, seconds in data.items()
            if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds >= 0}


def weights(sizes: dict[str, int], times: dict[str, float]) -> dict[str, float]:
    """Each group's weight: its recorded seconds, or its test count at the measured groups' seconds per test."""
    measured = [group for group in sizes if group in times]
    tests = sum(sizes[group] for group in measured)
    per_test = sum(times[group] for group in measured) / tests if tests else 1.0
    return {group: times[group] if group in times else size * per_test for group, size in sizes.items()}


def assign_groups(weight: dict[str, float], count: int) -> dict[str, int]:
    """Each group's share (1-based): the heaviest groups first, each to the share with the least weight so far."""
    load = [0.0] * count
    shares = {}
    for group, size in sorted(weight.items(), key=lambda pair: (-pair[1], pair[0])):
        share = min(range(count), key=lambda number: (load[number], number))
        shares[group] = share + 1
        load[share] += size
    return shares


def kept(nodeids: list[str], index: int, count: int, group_of, times: dict[str, float] | None = None) -> list[str]:
    """The node ids in share `index` of `count`, in their original order."""
    sizes = Counter(group_of(nodeid) for nodeid in nodeids)
    shares = assign_groups(weights(sizes, times or {}), count)
    return [nodeid for nodeid in nodeids if shares[group_of(nodeid)] == index]


def add_times(path: Path, seconds: dict[str, float]) -> None:
    """Add `seconds` to the groups recorded in `path` and write it back, sorted, to the hundredth of a second."""
    total = defaultdict(float, read_times(path))
    for group, value in seconds.items():
        total[group] += value
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({group: round(total[group], 2) for group in sorted(total)}, indent=0) + '\n')


def merge(paths: list[str], out: Path = TIMES_FILE) -> dict[str, float]:
    """One file from several shards' recordings: a group is only ever in one shard, so this is their union."""
    merged = {}
    for path in paths:
        merged.update(read_times(Path(path)))
    out.write_text(json.dumps({group: round(merged[group], 2) for group in sorted(merged)}, indent=0) + '\n')
    return merged


def pytest_addoption(parser):
    parser.addoption('--shard', default=None, metavar='I/N',
                     help='run only the I-th of N shares of the collected tests (whole modules; see tests/sharding.py)')
    parser.addoption('--shard-times', default=None, metavar='FILE',
                     help="add each module's seconds to FILE (JSON), for tests/shard_times.json")


def pytest_configure(config):
    config.shard = parse_shard(config.getoption('shard'))
    # Recorded where the reports all arrive: in the run itself, or in xdist's controller, never in a worker as well
    global _seconds
    recording = config.getoption('shard_times') and not hasattr(config, 'workerinput')
    _seconds = defaultdict(float) if recording else None


@pytest.hookimpl(tryfirst=True)   # before -m and -k deselect, so every phase splits the same full collection
def pytest_collection_modifyitems(config, items):
    if config.shard is None:
        return
    from tests.conftest import module_group
    index, count = config.shard
    keep = set(kept([item.nodeid for item in items], index, count, module_group, read_times()))
    dropped = [item for item in items if item.nodeid not in keep]
    if dropped:
        config.hook.pytest_deselected(items=dropped)
        items[:] = [item for item in items if item.nodeid in keep]


def pytest_runtest_logreport(report):
    if _seconds is None:
        return
    from tests.conftest import module_group
    _seconds[module_group(report.nodeid)] += report.duration


def pytest_sessionfinish(session):
    if _seconds:
        add_times(Path(session.config.getoption('shard_times')), _seconds)


if __name__ == '__main__':   # python -m tests.sharding merge FILES...
    if len(sys.argv) < 3 or sys.argv[1] != 'merge':
        sys.exit('usage: python -m tests.sharding merge FILE...')
    print(f'{len(merge(sys.argv[2:]))} groups written to {TIMES_FILE}')
