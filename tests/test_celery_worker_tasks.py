"""The worker knows every task in the code. A worker learns a task by importing its module, and answers one it has not
learnt with `Received unregistered task`: the task never runs, and the process that queued it sees nothing wrong. So
the tasks written in app/ are compared with those of a worker started as in production.
"""
import ast
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKER, EXAMPLE = 'celery_worker_docker', 'celery_worker.default'


def task_name(function: ast.FunctionDef, module: str) -> str | None:
    """What Celery calls a function that has the decorator `celery.task`: the `name` given there, else its dotted path.
    None for any other function."""
    for decorator in function.decorator_list:
        call = decorator if isinstance(decorator, ast.Call) else None
        if ast.unparse(call.func if call else decorator) == 'celery.task':
            given = [k.value.value for k in (call.keywords if call else []) if k.arg == 'name']
            return given[0] if given else f'{module}.{function.name}'
    return None


def tasks_in_code() -> set[str]:
    """The name of each task written under app/."""
    found = set()
    for path in (ROOT / 'app').rglob('*.py'):
        source = path.read_text()
        if 'celery.task' not in source:
            continue
        module = '.'.join(path.relative_to(ROOT).with_suffix('').parts).removesuffix('.__init__')
        names = [task_name(node, module) for node in ast.walk(ast.parse(source)) if isinstance(node, ast.FunctionDef)]
        found.update(name for name in names if name)
    return found


def imports_of(entry: str) -> set[str]:
    """The import statements of a worker's entry point."""
    return {ast.unparse(node) for node in ast.parse((ROOT / f'{entry}.py').read_text()).body
            if isinstance(node, ast.Import | ast.ImportFrom)}


def test_the_worker_knows_every_task_in_the_code():
    """In a fresh interpreter, as this one has imported everything."""
    code = f"import {WORKER} as w; print('TASKS', *w.celery.tasks)"
    done = subprocess.run([sys.executable, '-c', code], cwd=ROOT,  # noqa: S603 - the fixed code above, no shell
                          capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    known = next(line for line in done.stdout.splitlines() if line.startswith('TASKS ')).split()
    written = tasks_in_code()
    assert 'app.domain_check.check_domains_task' in written
    assert sorted(written - set(known)) == []


def test_the_example_worker_imports_what_the_worker_does():
    assert imports_of(EXAMPLE) == imports_of(WORKER)
