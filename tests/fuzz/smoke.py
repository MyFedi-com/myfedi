"""Runs every fuzz target for a few seconds each. Never collected by pytest.

    python -m tests.fuzz.smoke [--seconds N] [--jobs J] [targets...]

Run it in the test container, from the repository root:

    podman-compose -f compose.test.yaml exec -T -w /app test-runner \\
        python -m tests.fuzz.smoke --seconds 20

Each target is its own run_campaign subprocess, because atheris.Fuzz() exits the process and a crash must not take
the other targets down. It exits non-zero when a target left a crash-, timeout-, oom- or leak- artifact, exited
non-zero or did not finish in time. tests/test_fuzz_smoke.py tests this file without starting libFuzzer.

Artifacts and each run's campaign.log go to the gitignored tests/fuzz/.work/smoke/<target>/, emptied before every
run, not to the committed corpus. The coverage corpus is shared with run_campaign.
"""

import argparse
import concurrent.futures
import os
import pathlib
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass

from tests.fuzz.targets import REGISTRY

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SMOKE_ROOT = pathlib.Path('tests/fuzz/.work/smoke')

# libFuzzer's artifacts that mean a finding. Not slow-unit-: it is written without failing the run, and a budgeted
# target's real limit is -timeout.
FAILURE_PREFIXES = ('crash-', 'timeout-', 'oom-', 'leak-')

# Allowed past --seconds before a campaign is killed: -max_total_time starts counting only after libFuzzer has loaded
# and replayed the corpus.
GRACE_SECONDS = 120

# libFuzzer's final stats line, e.g. "#90984\tDONE   cov: 90 ft: 513 corp: ...".
_DONE_LINE = re.compile(r'^#\d+\s+DONE\b.*$', re.MULTILINE)


@dataclass(frozen=True)
class Result:
    """One target's outcome."""
    name: str
    returncode: int | None  # None: killed after the grace period
    artifacts: tuple[str, ...]
    summary: str  # libFuzzer's DONE line, or '' if it never printed one

    @property
    def failed(self) -> bool:
        return self.returncode != 0 or bool(self.artifacts)


def parse_args(argv):
    """The command line, with unknown targets and non-positive numbers refused. No targets means all of them."""
    parser = argparse.ArgumentParser(
        prog='python -m tests.fuzz.smoke',
        description='Run every fuzz target (or the named ones) for a short campaign each.')
    parser.add_argument('--seconds', type=int, default=20,
                        help='libFuzzer -max_total_time per target (default 20)')
    parser.add_argument('--jobs', type=int, default=1,
                        help='targets run at once (default 1). More is faster, but '
                             'budgeted targets then share the CPU and a -timeout '
                             'set for an idle machine can trip on a busy one.')
    parser.add_argument('targets', nargs='*', metavar='target',
                        help='target names (default: every registered target)')
    args = parser.parse_args(argv)
    unknown = [name for name in args.targets if name not in REGISTRY]
    if unknown:
        parser.error(f'unknown target(s): {", ".join(unknown)}; '
                     f'known: {", ".join(sorted(REGISTRY))}')
    if args.seconds < 1:
        parser.error('--seconds must be at least 1')
    if args.jobs < 1:
        parser.error('--jobs must be at least 1')
    if not args.targets:
        args.targets = sorted(REGISTRY)
    return args


def artifact_dir(name: str) -> pathlib.Path:
    """Where one target's artifacts and log go, relative to the repository root."""
    return SMOKE_ROOT / name


def campaign_command(name: str, seconds: int) -> list[str]:
    """The run_campaign invocation for one target. Its paths are relative to the repository root."""
    return [sys.executable, '-m', 'tests.fuzz.run_campaign', name,
            f'-max_total_time={seconds}',
            f'-artifact_prefix={artifact_dir(name)}/']


def find_artifacts(directory: pathlib.Path) -> tuple[str, ...]:
    """The names of the finding artifacts in `directory`, sorted."""
    if not directory.is_dir():
        return ()
    return tuple(sorted(p.name for p in directory.iterdir()
                        if p.is_file() and p.name.startswith(FAILURE_PREFIXES)))


def last_done_line(log: str) -> str:
    """libFuzzer's last DONE line in `log`, or ''."""
    matches = _DONE_LINE.findall(log)
    return matches[-1].strip() if matches else ''


def run_target(name: str, seconds: int, root: pathlib.Path = REPO_ROOT,
               run=subprocess.run) -> Result:
    """Run one target's campaign and read back what it left behind.

    `run` is a parameter so tests can stand in for subprocess.run.
    """
    directory = root / artifact_dir(name)
    shutil.rmtree(directory, ignore_errors=True)
    directory.mkdir(parents=True)
    log_path = directory / 'campaign.log'
    with open(log_path, 'wb') as log:
        try:
            completed = run(campaign_command(name, seconds), cwd=root, stdout=log,
                            stderr=subprocess.STDOUT, timeout=seconds + GRACE_SECONDS)
            returncode = completed.returncode
        except subprocess.TimeoutExpired:
            returncode = None
    summary = last_done_line(log_path.read_text(encoding='utf-8', errors='replace'))
    return Result(name, returncode, find_artifacts(directory), summary)


def describe(result: Result) -> str:
    """The report line for one target."""
    if not result.failed:
        return f'ok    {result.name}: {result.summary or "(no DONE line)"}'
    if result.returncode is None:
        why = f'did not finish within --seconds + {GRACE_SECONDS}s'
    elif result.artifacts:
        why = 'left ' + ', '.join(result.artifacts)
    else:
        why = f'exited {result.returncode}'
    if result.artifacts and result.returncode not in (0, None):
        why += f' (exited {result.returncode})'
    return f'FAIL  {result.name}: {why} -- see {artifact_dir(result.name)}/campaign.log'


def run_all(targets, seconds: int, jobs: int, runner=run_target) -> list[Result]:
    """Run every target, `jobs` at a time, printing each result in the order given."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = [pool.submit(runner, name, seconds) for name in targets]
        results = []
        for future in futures:
            result = future.result()
            print(describe(result), flush=True)
            results.append(result)
    return results


def main(argv=None, runner=run_target) -> int:
    """Run the smoke campaign and return the exit status: 1 when any target failed."""
    args = parse_args(sys.argv[1:] if argv is None else argv)
    print(f'smoke: {len(args.targets)} target(s), {args.seconds}s each, {args.jobs} at a time',
          flush=True)
    results = run_all(args.targets, args.seconds, args.jobs, runner=runner)
    failed = [r.name for r in results if r.failed]
    if failed:
        print(f'smoke: {len(failed)} of {len(results)} target(s) failed: {", ".join(failed)}')
        return 1
    print(f'smoke: all {len(results)} target(s) clean')
    return 0


if __name__ == '__main__':
    os.chdir(REPO_ROOT)
    sys.exit(main())
