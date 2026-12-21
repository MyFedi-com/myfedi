"""Fail a branch for every security lint finding on a line it added.

ruff's `S` rules (flake8-bandit) find tens of thousands of patterns in code that
predates this gate, most of it upstream's: a `noqa` on each would conflict with
every upstream merge. So this gate judges only the lines a branch adds, as
check_changed_line_coverage.py does for coverage, and the existing findings are
worked off in changes of their own.

Usage:

    python tests/check_new_lint_findings.py <base-ref> [paths...]

It runs `ruff check --select S` over the given paths (the whole repository when
none are given) and `git diff --unified=0 <base-ref>` over the same paths, and
reports each finding that falls on an added line. That is the working tree, new
files included, so a change is judged before it is committed; in CI's clean
checkout it is what was pushed. `S101` (`assert`)
is not reported under tests/, where assert is the point. A finding the author
has judged safe takes `# noqa: S<code>` with the reason beside it, which ruff
honours, so it never reaches this gate.

This script FAILS CLOSED (exit 2): ruff missing or failing, unreadable ruff
output, or a git failure is an error, never "no findings".

Exit codes: 0 no finding on an added line, 1 at least one, 2 the gate could not
reach a verdict.
"""
import json
import os
import subprocess
import sys

# Run as a script, the directory on sys.path is tests/ itself: the repository root is added so the import below
# names the same module the tests import.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests.check_changed_line_coverage import GateError, parse_added_lines, run_git  # noqa: E402

RULES = 'S'
# Applied by ruff itself, so a finding it describes never reaches the report
TEST_IGNORES = "lint.per-file-ignores = {'tests/**' = ['S101']}"


def ruff_findings(paths):
    """ruff's findings over paths, as (repo-relative file, line, code, message) tuples."""
    command = [os.environ.get('RUFF', 'ruff'), 'check', '--select', RULES, '--config', TEST_IGNORES,
               '--output-format', 'json', '--exit-zero', '--no-cache', *paths]
    try:
        result = subprocess.run(command, capture_output=True, text=True)  # noqa: S603 a fixed argument list, no shell
    except OSError as exc:
        raise GateError(f'cannot run ruff: {exc}') from exc
    if result.returncode != 0:
        raise GateError(f'ruff failed: {result.stderr.strip() or "exit " + str(result.returncode)}')
    try:
        report = json.loads(result.stdout)
    except ValueError as exc:
        raise GateError(f'ruff output is not JSON: {exc}') from exc
    if not isinstance(report, list):
        raise GateError('ruff output is not a list of findings')
    cwd = os.getcwd()
    findings = []
    for item in report:
        try:
            filename = os.path.relpath(item['filename'], cwd)
            findings.append((filename, int(item['location']['row']), item['code'], item['message']))
        except (KeyError, TypeError, ValueError) as exc:
            raise GateError(f'cannot read ruff finding {item!r}') from exc
    return findings


def untracked(paths):
    """The files git does not know yet and does not ignore: every line of one is new."""
    command = ['git', 'ls-files', '-z', '--others', '--exclude-standard', '--', *paths]
    result = subprocess.run(command, capture_output=True, text=True)  # noqa: S603 a fixed argument list, no shell
    if result.returncode != 0:
        raise GateError(f'git ls-files failed: {result.stderr.strip()}')
    return set(filter(None, result.stdout.split('\0')))


def new_findings(findings, added, new_files=()):
    """The findings that fall on an added line, or in a new file."""
    return sorted(f for f in findings if f[0] in new_files or f[1] in added.get(f[0], ()))


def main(argv):
    if not argv or argv[0].startswith('-'):
        print('usage: python tests/check_new_lint_findings.py <base-ref> [paths...]', file=sys.stderr)
        return 2
    base, paths = argv[0], argv[1:] or ['.']
    try:
        added = parse_added_lines(run_git(base, paths, to=''))
        found = new_findings(ruff_findings(paths), added, untracked(paths))
    except GateError as exc:
        print(f'check_new_lint_findings: {exc}', file=sys.stderr)
        return 2
    for filename, line, code, message in found:
        print(f'{filename}:{line}: {code} {message}')
    if found:
        print(f'{len(found)} security lint finding(s) on added lines: fix each, or mark it '
              '`# noqa: <code>` with the reason it is safe', file=sys.stderr)
        return 1
    print(f'No security lint finding on the lines added since {base}.')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
