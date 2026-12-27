"""scripts/run_tests.sh --affected, and the recording a run makes, with podman-compose, npm and the selector replaced by
stubs that note how they were called: which pytest runs, over what, with how many workers.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / 'scripts/run_tests.sh'

COMPOSE = '''#!/bin/sh
shift 2
echo "$*" >> "$CALLS"
case "$*" in
    *" pytest "*"-m not serial"*) [ -n "$CHANGES" ] && echo changed > changed; exit "${PARALLEL:-0}" ;;
    *" pytest "*"-m serial"*) exit "${SERIAL:-5}" ;;
    *" pytest "*) exit "${PLAIN:-0}" ;;
esac
'''
SELECTOR = '''
import os, sys
with open(os.environ['CALLS'], 'a') as calls:
    print('selector', *sys.argv[1:], file=calls)
if sys.argv[1] == 'select':
    print(os.environ['CHOSEN'])
if sys.argv[1] == 'tree':
    print('tree-changed' if os.path.exists('changed') else 'tree-id')
'''


@pytest.fixture
def run(tmp_path):
    """`run(*args, **env)` runs the script in a scratch checkout. The stubs are steered by environment variables: CHOSEN
    is what the selector prints, and PARALLEL, SERIAL and PLAIN are the exit statuses of the pytest phases. The result
    also has `calls`, every stub call, and `pytests`, the pytest commands among them."""
    root, stubs = tmp_path / 'checkout', tmp_path / 'stubs'
    (root / 'scripts').mkdir(parents=True)
    (root / 'tests').mkdir()
    stubs.mkdir()
    shutil.copy(SCRIPT, root / 'scripts')
    (root / 'tests/impact_select.py').write_text(SELECTOR)
    (root / 'tests/check_new_lint_findings.py').write_text('import sys\nprint("linted since", sys.argv[1])')
    for name, text in {'podman-compose': COMPOSE, 'npm': '#!/bin/sh\n', 'node': '#!/bin/sh\n',
                       'ruff': '#!/bin/sh\n'}.items():
        (stubs / name).write_text(text)
        (stubs / name).chmod(0o755)
    env = {'PATH': f'{stubs}:{os.environ["PATH"]}', 'CALLS': str(tmp_path / 'calls'), 'HOME': str(tmp_path),
           'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'}
    for command in (['init', '-qb', 'main'], ['-c', 'user.name=a', '-c', 'user.email=a@test.example', 'commit', '-qm',
                                              'x', '--allow-empty']):
        subprocess.run(['git', *command], cwd=root, env=env, check=True)  # noqa: S603, S607 - in tmp_path

    def call(*args, **extra):
        (tmp_path / 'calls').write_text('')
        done = subprocess.run(['bash', 'scripts/run_tests.sh', *args],  # noqa: S603, S607 - our own script
                              cwd=root, env={**env, **extra},
                              capture_output=True, text=True, timeout=30)
        done.calls = (tmp_path / 'calls').read_text().splitlines()
        done.pytests = [line.split('test-runner ', 1)[1] for line in done.calls if ' pytest ' in f'{line} ']
        return done
    return call


def test_the_chosen_modules_run_in_parallel_then_their_serial_tests(run):
    done = run('--affected', '-q', CHOSEN='tests/test_a.py\ntests/test_b.py')
    assert done.returncode == 0, done.stderr
    assert done.calls[0] == 'selector select'
    parallel, serial = done.pytests
    assert parallel.endswith("pytest -p tests.impact_recorder -n 2 --dist loadgroup --max-worker-restart 0 -m not serial "
                             "tests/test_a.py tests/test_b.py -q")
    assert serial.endswith('pytest -p tests.impact_recorder -m serial tests/test_a.py tests/test_b.py -q')


def test_the_security_lint_of_a_branch_never_pushed_starts_at_main(run, tmp_path):
    def git(*args):
        done = subprocess.run(['git', *args], cwd=tmp_path / 'checkout',  # noqa: S603, S607 - in tmp_path
                              env={**os.environ, 'HOME': str(tmp_path)}, check=True, capture_output=True, text=True)
        return done.stdout.strip()
    main = git('rev-parse', 'main')
    git('switch', '-qc', 'feat/x')
    git('-c', 'user.name=a', '-c', 'user.email=a@test.example', '-c', 'commit.gpgsign=false',
        'commit', '-qm', 'y', '--allow-empty')
    assert f'linted since {main}' in run('--affected', CHOSEN='').stdout
    assert 'linted since other' in run('--affected', CHOSEN='', LINT_BASE='other').stdout
    git('branch', '-qD', 'main')
    assert 'the security lint on added lines did not run' in run('--affected', CHOSEN='').stderr


def test_no_more_workers_than_usual(run):
    done = run('--affected', CHOSEN='\n'.join(f'tests/test_{n}.py' for n in range(9)), PYTEST_WORKERS='3')
    assert ' -n 3 ' in done.pytests[0]


def test_one_module_runs_as_it_does_by_name(run):
    call, = run('--affected', CHOSEN='tests/test_a.py').pytests
    assert call.endswith(' python -m pytest -p tests.impact_recorder tests/test_a.py')


def test_a_base_is_passed_on_and_anything_else_goes_to_pytest(run):
    assert run('--affected', 'HEAD', '-x', CHOSEN='tests/test_a.py').calls[0] == 'selector select HEAD'
    done = run('--affected', 'not-a-commit', CHOSEN='tests/test_a.py')
    assert done.calls[0] == 'selector select'
    assert done.pytests[0].endswith(' tests/test_a.py not-a-commit')


def test_no_affected_module_starts_no_stack(run):
    done = run('--affected', CHOSEN='')
    assert done.returncode == 0 and 'no test module is affected' in done.stdout
    assert done.calls == ['selector select']


@pytest.mark.parametrize('results, status', [
    ({'PARALLEL': '5', 'SERIAL': '0'}, 0), ({'PARALLEL': '5', 'SERIAL': '1'}, 1),
    ({'PARALLEL': '1', 'SERIAL': '0'}, 1), ({'PARALLEL': '0', 'SERIAL': '5'}, 0),
])
def test_the_exit_status_of_the_two_phases(run, results, status):
    assert run('--affected', CHOSEN='tests/test_a.py\ntests/test_b.py', **results).returncode == status


@pytest.mark.parametrize('args, extra', [
    (('--affected',), {'CHOSEN': 'ALL'}), ((), {}), (('tests/', '-q'), {}), (('--cov=app',), {}),
    (('--deselect', 'tests/test_a.py::test_x'), {}), (('--affected',), {'CHOSEN': 'tests/test_a.py\ntests/test_b.py'}),
    (('--affected',), {'CHOSEN': 'tests/test_a.py'}), ((), {'PYTEST_WORKERS': '1'}),
    ((), {'PARALLEL': '1'}), ((), {'SERIAL': '1'}), (('--affected',), {'CHOSEN': 'tests/test_a.py', 'PLAIN': '1'}),
])
def test_a_run_is_recorded_whether_it_passes_or_not(run, args, extra):
    done = run(*args, **extra)
    assert done.returncode == int('1' in (extra.get('PARALLEL'), extra.get('SERIAL'), extra.get('PLAIN'))), done.stderr
    assert done.pytests
    for call in done.pytests:
        assert call.startswith('env IMPACT_DIR=/app/tmp/impact-map.') and ' python -m pytest -p tests.impact_recorder ' in f'{call} '
    installs = [call for call in done.calls if call.startswith('selector install')]
    assert len(installs) == 1 and installs[0].startswith('selector install tmp/impact-map.')
    assert installs[0].endswith(' tree-id')


def test_the_recorder_loads_as_a_whole_run_starts_it():
    """`-p` is imported before pytest puts the repository on sys.path, so how pytest is started decides whether it can."""
    done = subprocess.run([sys.executable, '-m', 'pytest',  # noqa: S603 - a fixed command
                           '-p', 'tests.impact_recorder', '--version'],
                          cwd=SCRIPT.parent.parent, env={'PATH': os.environ['PATH']}, capture_output=True, text=True,
                          timeout=50)
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize('args, extra', [
    ((), {'IMPACT_RECORD': '0'}), (('--shard=1/4',), {}), (('--lf',), {}),
    (('--affected', '--last-failed'), {'CHOSEN': 'tests/test_a.py'}), ((), {'CONTAINER_CONNECTION': 'other'}), (('tests/test_a.py',), {}),
])
def test_other_runs_record_nothing(run, args, extra):
    done = run(*args, **extra)
    assert done.returncode == 0, done.stderr
    assert done.pytests and not any('impact' in call or 'install' in call for call in done.calls)


def test_a_tree_changed_meanwhile_leaves_the_map(run):
    done = run(CHANGES='yes')
    assert 'the tree changed during the run; the map for --affected stays as it was' in done.stderr
    assert not any('selector install' in call for call in done.calls)
