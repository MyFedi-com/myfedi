"""tests/check_new_lint_findings.py: the gate that fails a branch for a security lint finding on a line it added.

git and ruff are stubs of subprocess.run (the test container has no git history), except in the last tests, which run
the real ruff so that the rule selection and the tests/ exemption are checked against ruff itself.
"""
import json
import shutil
import subprocess

import pytest

from tests import check_new_lint_findings as gate
from tests.check_changed_line_coverage import GateError


def diff_for(path, start, count):
    return (f'diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n'
            f'@@ -{start},0 +{start},{count} @@\n' + '+x\n' * count)


def finding(path, row, code='S608', message='Possible SQL injection'):
    """One finding as ruff's JSON output gives it."""
    return {'filename': path, 'location': {'row': row, 'column': 1}, 'code': code, 'message': message}


@pytest.fixture
def stub(monkeypatch, tmp_path):
    """Stub subprocess.run: `git` answers state['diff'], `ruff` answers state['ruff'] (a list, or raw text)."""
    monkeypatch.chdir(tmp_path)
    state = {'diff': '', 'untracked': '', 'ruff': [], 'ruff_rc': 0, 'git_rc': 0, 'ls_rc': 0, 'calls': []}

    def run(command, capture_output, text):
        state['calls'].append(command)
        if command[:2] == ['git', 'ls-files']:
            return subprocess.CompletedProcess(command, state['ls_rc'], state['untracked'], 'no list')
        if command[0] == 'git':
            return subprocess.CompletedProcess(command, state['git_rc'], state['diff'], 'bad ref')
        out = state['ruff'] if isinstance(state['ruff'], str) else json.dumps(state['ruff'])
        return subprocess.CompletedProcess(command, state['ruff_rc'], out, 'ruff broke')

    monkeypatch.setattr(gate.subprocess, 'run', run)
    return state


def test_a_finding_on_an_added_line_fails(stub, tmp_path, capsys):
    stub['diff'] = diff_for('app/x.py', 10, 3)
    stub['ruff'] = [finding(str(tmp_path / 'app/x.py'), 11)]
    assert gate.main(['base']) == 1
    assert 'app/x.py:11: S608 Possible SQL injection' in capsys.readouterr().out


def test_a_finding_on_an_untouched_line_passes(stub, tmp_path, capsys):
    stub['diff'] = diff_for('app/x.py', 10, 3)
    stub['ruff'] = [finding(str(tmp_path / 'app/x.py'), 9), finding(str(tmp_path / 'app/y.py'), 11)]
    assert gate.main(['base']) == 0
    assert 'No security lint finding' in capsys.readouterr().out


def test_a_finding_in_a_file_not_yet_added_fails(stub, tmp_path, capsys):
    stub['untracked'] = 'app/new one.py\0app/other.py\0'
    stub['ruff'] = [finding(str(tmp_path / 'app/new one.py'), 9), finding(str(tmp_path / 'app/x.py'), 9)]
    assert gate.main(['base']) == 1
    assert capsys.readouterr().out.splitlines() == ['app/new one.py:9: S608 Possible SQL injection']


def test_no_list_of_new_files_is_an_error(stub, capsys):
    stub['ls_rc'] = 128
    assert gate.main(['base']) == 2
    assert 'git ls-files failed: no list' in capsys.readouterr().err


def test_ruff_runs_the_security_rules_with_the_tests_exemption_over_the_given_paths(stub):
    gate.main(['base', 'app/', 'tests/'])
    ruff = next(c for c in stub['calls'] if c[0] != 'git')
    assert ruff[ruff.index('--select') + 1] == 'S'
    assert gate.TEST_IGNORES in ruff and '--exit-zero' in ruff
    assert ruff[-2:] == ['app/', 'tests/']
    git = next(c for c in stub['calls'] if c[0] == 'git')
    assert 'base' in git and 'base..HEAD' not in git  # so uncommitted work is judged too
    assert git[-2:] == ['app/', 'tests/']


def test_the_whole_repository_by_default(stub):
    gate.main(['base'])
    assert all(c[-1] == '.' for c in stub['calls'])


@pytest.mark.parametrize('ruff, rc', [('not json', 0), ('{"a": 1}', 0), ([{'filename': 'x'}], 0), ([], 2)])
def test_unreadable_ruff_output_or_a_ruff_failure_is_an_error(stub, ruff, rc, capsys):
    stub['ruff'], stub['ruff_rc'] = ruff, rc
    assert gate.main(['base']) == 2
    assert 'check_new_lint_findings:' in capsys.readouterr().err


def test_a_git_failure_is_an_error(stub):
    stub['git_rc'] = 128
    assert gate.main(['base']) == 2


def test_ruff_missing_is_an_error(monkeypatch):
    monkeypatch.setenv('RUFF', '/nonexistent/ruff')
    with pytest.raises(GateError):
        gate.ruff_findings(['.'])


def test_no_base_ref_is_a_usage_error(capsys):
    assert gate.main([]) == 2
    assert gate.main(['--help']) == 2
    assert 'check_new_lint_findings.py <base-ref>' in capsys.readouterr().err


@pytest.mark.skipif(shutil.which('ruff') is None, reason='ruff is not installed here')
def test_real_ruff_reports_s_rules_and_exempts_assert_in_tests(tmp_path, monkeypatch):
    (tmp_path / 'tests').mkdir()
    (tmp_path / 'app.py').write_text('import subprocess\nsubprocess.call("x", shell=True)\nassert True\n')
    (tmp_path / 'tests' / 'test_a.py').write_text('assert True\n')
    monkeypatch.chdir(tmp_path)
    codes = {(f, c) for f, _, c, _ in gate.ruff_findings(['.'])}
    assert ('app.py', 'S602') in codes and ('app.py', 'S101') in codes
    assert not any(f.startswith('tests') for f, _ in codes)


@pytest.mark.skipif(shutil.which('ruff') is None, reason='ruff is not installed here')
def test_real_ruff_honours_noqa(tmp_path, monkeypatch):
    (tmp_path / 'app.py').write_text('import subprocess\nsubprocess.call("x", shell=True)  # noqa: S602 fixed input\n')
    monkeypatch.chdir(tmp_path)
    assert all(c != 'S602' for _, _, c, _ in gate.ruff_findings(['.']))
