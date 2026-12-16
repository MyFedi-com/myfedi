"""Every blueprint module imports cleanly in a fresh interpreter, whichever is first.

U-circular-import, fixed. `app.community.routes` imports `app.activitypub.signature`,
which runs `app/activitypub/__init__.py` and so `app.activitypub.routes`, which did
`from app.community.routes import show_community` -- while `app.community.routes`
was still mid-import, with `show_community` not yet defined. Whichever package
started first won: importing `app.community` (or anything that reaches it first,
such as `app.instance.util`) before `app.activitypub` raised ImportError.
`app.activitypub.routes` now imports the module and looks the function up when it
is called.

tests/conftest.py primes `app.activitypub.signature` for the session, which hides
every such cycle from the rest of the suite, so these rows import each module in a
fresh interpreter instead. The same probe found six MORE cycles, not registered
before; they were listed as strict xfails and are all fixed the same way, each
importer taking the module and looking the name up when it is called.

The blueprint list missed the service layer: `app.shared.post` (and community, feed,
user) reaches every blueprint through `app.activitypub`, whose routes then import
names from the half-loaded shared module, and `app.api.alpha` did the same through
`app.community.routes`. tests/conftest.py no longer primes anything, so
tests/test_shared_post_lifecycle.py run alone failed at collection. Every module
under app/ is now probed, not a hand-kept list.

SPEED. Each row used to start its own interpreter, and 1.1s of every 1.6s import
was the same third-party packages (SQLAlchemy, marshmallow, alembic ...): about
five minutes for the file. A zygote process now imports every module that
`import app` pulls in EXCEPT app's own and config, once, then forks a child per
row; the child imports the row's module with no app module loaded, which is the
fresh-interpreter condition these rows test. Third-party packages never import
app, so having them loaded already cannot hide a cycle.

Importing any `app.x` imports the `app` package first, whatever x is, and that was
0.87s of every 0.9s row: seven minutes. So a second zygote imports `app` itself
before it forks, which leaves a child where a fresh interpreter importing `app.x`
is once Python gets to x. `app` and `config` are still probed with neither loaded.
"""
import json
import os
import pathlib
import subprocess
import sys

import pytest

# Every cycle the probe found is fixed (owner ruling: post.routes, user.routes,
# auth.util, chat.util, feed.routes, topic.routes). A new one is a plain failure.
STILL_CIRCULAR = {}

APP = pathlib.Path(__file__).resolve().parent.parent / 'app'

MODULES = sorted(
    '.'.join(('app',) + path.relative_to(APP).with_suffix('').parts).removesuffix('.__init__')
    for path in APP.rglob('*.py')
    if '__pycache__' not in path.parts
) + ['config']   # config.py imported app.constants, so app/__init__ (from config import Config) cycled


PROBE_TIMEOUT = 120

# Lists what importing every app module loads besides app's own modules and config.
# `import app` alone is not enough: create_app imports the blueprints inside a
# function, so their packages would still be imported once per row.
_PRELOAD_LISTER = r'''
import importlib, json, sys
for name in json.loads(sys.argv[1]):
    try:
        importlib.import_module(name)
    except BaseException:
        pass
print(json.dumps(sorted(n for n in sys.modules if n.split('.')[0] not in ('app', 'config'))))
'''

# Imports the preload list, says `ready`, then forks one child per module name read
# from stdin. The child imports that module; the parent answers with one JSON line.
_ZYGOTE = r'''
import importlib, json, os, signal, sys, traceback
for name in json.loads(sys.stdin.readline()):
    try:
        importlib.import_module(name)
    except BaseException:
        pass
for name in json.loads(sys.stdin.readline()):
    importlib.import_module(name)   # an error ends the zygote, and so fails its rows
print('ready', flush=True)
for line in sys.stdin:
    module = line.strip()
    read_end, write_end = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(read_end)
        signal.alarm(%d)
        code = 0
        try:
            importlib.import_module(module)
        except BaseException:
            code = 1
            os.write(write_end, traceback.format_exc().encode())
        os.close(write_end)
        os._exit(code)
    os.close(write_end)
    stderr = b''
    while chunk := os.read(read_end, 65536):
        stderr += chunk
    os.close(read_end)
    _, status = os.waitpid(pid, 0)
    print(json.dumps({'code': os.waitstatus_to_exitcode(status),
                      'stderr': stderr.decode(errors='replace')}), flush=True)
''' % PROBE_TIMEOUT


def preload_list() -> list:
    result = subprocess.run([sys.executable, '-c', _PRELOAD_LISTER, json.dumps(MODULES)], capture_output=True,
                            text=True, env=os.environ.copy(), timeout=PROBE_TIMEOUT, check=True)
    return json.loads(result.stdout.strip().splitlines()[-1])


class Zygote:
    def __init__(self, preload, packages=()):
        """`packages`: imported, after the preload, in the process every child is forked from."""
        self.process = subprocess.Popen([sys.executable, '-c', _ZYGOTE], stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, text=True, env=os.environ.copy())
        self.process.stdin.write(json.dumps(preload) + '\n' + json.dumps(packages) + '\n')
        self.process.stdin.flush()
        assert self.process.stdout.readline().strip() == 'ready'

    def probe(self, module) -> dict:
        self.process.stdin.write(module + '\n')
        self.process.stdin.flush()
        return json.loads(self.process.stdout.readline())

    def close(self):
        self.process.stdin.close()
        self.process.wait(timeout=PROBE_TIMEOUT)


@pytest.fixture(scope='module')
def preloaded():
    return preload_list()


@pytest.fixture(scope='module')
def zygote(preloaded):
    started = Zygote(preloaded)
    yield started
    started.close()


@pytest.fixture(scope='module')
def app_zygote(preloaded):
    started = Zygote(preloaded, ['app'])
    yield started
    started.close()


def test_the_zygote_preloads_nothing_of_apps_own(preloaded):
    assert not [name for name in preloaded if name.split('.')[0] in ('app', 'config')]


def test_a_cycle_is_found_with_its_package_already_imported(tmp_path, monkeypatch):
    """What app_zygote does to `app`: the package is loaded, and a cycle between its modules still fails."""
    package = tmp_path / 'cyclic'
    package.mkdir()
    (package / '__init__.py').write_text('')
    (package / 'first.py').write_text('from cyclic.second import b\na = 1\n')
    (package / 'second.py').write_text('from cyclic.first import a\nb = 1\n')
    (package / 'alone.py').write_text('')
    monkeypatch.setenv('PYTHONPATH', str(tmp_path))
    started = Zygote([], ['cyclic'])
    try:
        assert started.probe('cyclic.alone')['code'] == 0
        for module in ('cyclic.first', 'cyclic.second', 'cyclic.first'):   # a child's import stays in the child
            assert 'partially initialized module' in started.probe(module)['stderr']
    finally:
        started.close()


def test_a_package_that_does_not_import_fails_the_zygote(tmp_path, monkeypatch):
    (tmp_path / 'broken_package.py').write_text('raise RuntimeError')
    monkeypatch.setenv('PYTHONPATH', str(tmp_path))
    with pytest.raises(AssertionError):
        Zygote([], ['broken_package'])


def test_a_failing_import_is_reported_with_its_traceback(zygote):
    result = zygote.probe('app.no_such_module_here')

    assert result['code'] == 1
    assert 'ModuleNotFoundError' in result['stderr']


@pytest.mark.parametrize('module', [
    pytest.param(module, marks=pytest.mark.xfail(strict=True, reason=STILL_CIRCULAR[module]))
    if module in STILL_CIRCULAR else module
    for module in MODULES
])
def test_the_module_imports_first_in_a_fresh_interpreter(request, module):
    result = request.getfixturevalue('app_zygote' if module.startswith('app.') else 'zygote').probe(module)

    assert result['code'] == 0, result['stderr'][-2000:]
