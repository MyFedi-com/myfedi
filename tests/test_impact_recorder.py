"""tests/impact_recorder.py: what a test module runs and reads ends up in its bucket, whatever ran before it.

The logic is tested on recorders made here, over a directory of their own and with another tool id, so a run of the
suite that is itself being recorded is left alone. The last tests record a small project in a pytest of its own.
"""
import functools
import importlib
import io
import json
import os
import runpy
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import jinja2
import pytest

from tests import impact_recorder, impact_select
from tests.impact_recorder import OUTSIDE, SESSION, Hooks, Recorder

A, B = 'tests/test_a.py', 'tests/test_b.py'


@pytest.fixture
def recorder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    made = Recorder(root=str(tmp_path) + os.sep, tool=3)
    made.on = True
    return made


def compiled(recorder, name, source='def f():\n    return 1\n'):
    scope = {'functools': functools}
    exec(compile(source, recorder.root + name, 'exec'), scope)  # noqa: S102 - source from the tests below
    return scope


def test_a_function_of_the_repository_is_recorded_and_others_are_not(recorder):
    f = compiled(recorder, 'app/x.py')['f']
    assert recorder.started(f.__code__, 0) is sys.monitoring.DISABLE
    assert recorder.started(json.dumps.__code__, 0) is sys.monitoring.DISABLE
    assert recorder.records == {OUTSIDE: {'code': {('app/x.py', 'f')}, 'read': set(), 'listed': set(),
                                          'spawned': set()}}


def test_paths(recorder, tmp_path):
    assert recorder.inside('a/../b.txt') == 'b.txt'
    assert recorder.inside(b'b.txt') == 'b.txt'
    assert recorder.inside(tmp_path / 'c') == 'c'
    assert recorder.inside(tmp_path) == ''
    assert recorder.inside('/etc/passwd') is None
    assert recorder.inside(str(tmp_path) + '-beside/x') is None
    assert recorder.inside(7) is None


def test_a_path_when_the_working_directory_is_gone(recorder, monkeypatch):
    def gone():
        raise FileNotFoundError
    monkeypatch.setattr(impact_recorder.os, 'getcwd', gone)
    assert recorder.inside('x') is None


@pytest.fixture
def watching(recorder):
    recorder.watch()
    yield recorder
    while recorder.undo:
        recorder.undo.pop()()


def at(recorder, name, source, **scope):
    exec(compile(source, recorder.root + name, 'exec'),  # noqa: S102 - source from the tests below
         {'os': os, 'Path': Path, **scope})


def test_what_is_opened_listed_and_started(watching, tmp_path):
    for name in ('a.txt', 'b.txt', 'c.txt', 'd.txt'):
        (tmp_path / name).write_text('x')
    (tmp_path / 'app').mkdir()
    (tmp_path / '__pycache__').mkdir()
    watching.enter(A, A)
    open('a.txt').close()
    Path('b.txt').read_text()
    os.close(os.open('c.txt', os.O_RDONLY))
    os.close(os.open('written.txt', os.O_WRONLY | os.O_CREAT))
    os.close(os.open('app', os.O_RDONLY | os.O_DIRECTORY))
    open('written.txt', 'w').close()
    open('d.txt', 'r+').close()
    os.listdir('__pycache__')
    os.listdir()
    os.scandir(None).close()
    assert not list(Path('app').glob('*'))
    subprocess.run(['true'], check=True)  # noqa: S607 - a fixed command
    subprocess.run('true', check=True)  # noqa: S607 - a fixed command
    subprocess.run('exit 0', shell=True, check=True)  # noqa: S602, S607 - a fixed command
    subprocess.run(['shown'], executable='/bin/true', check=True)  # noqa: S607 - a fixed command
    os.system('exit 0')  # noqa: S605, S607 - a fixed command
    os.waitpid(os.posix_spawn('/bin/true', ['true'], {}), 0)
    assert watching.records == {A: {'code': set(), 'read': {'a.txt', 'b.txt', 'c.txt'}, 'listed': {'', 'app'},
                                    'spawned': {'true', 'sh'}}}


def test_a_fork_is_noted(recorder, monkeypatch):
    monkeypatch.setattr(os, 'fork', lambda: 1)
    recorder.watch()
    try:
        assert os.fork() == 1
    finally:
        while recorder.undo:
            recorder.undo.pop()()
    assert recorder.records[OUTSIDE]['spawned'] == {'fork'}


def test_a_recorder_within_a_recorder():
    """As these tests are in a recorded run: each notes the call."""
    outer, inner = [], []
    once = impact_recorder.Watched(lambda path: path, outer.append)
    assert impact_recorder.Watched(once, inner.append)('a.txt') == 'a.txt'
    assert outer == inner == ['a.txt']


def test_nothing_is_noted_when_off(watching, tmp_path):
    watching.on = False
    (tmp_path / 'a.txt').write_text('x')
    open('a.txt').close()
    os.close(os.open('a.txt', os.O_RDONLY))
    os.listdir('.')
    subprocess.run(['true'], check=True)  # noqa: S607 - a fixed command
    assert watching.records == {}


def test_what_is_watched_is_put_back_and_behaves_as_before(recorder, tmp_path):
    before = open, os.open, os.scandir, subprocess.Popen.__init__, set(os.supports_fd), set(os.supports_dir_fd)
    recorder.watch()
    try:
        assert open is not before[0] and io.open is open and open.__name__ == 'open'
        assert shutil.rmtree.avoids_symlink_attacks and os.scandir in os.supports_fd and os.open in os.supports_dir_fd
        assert type('Holder', (), {'open': open})().open(tmp_path / 'x', 'w').close() is None   # no method of it
    finally:
        while recorder.undo:
            recorder.undo.pop()()
    assert before == (open, os.open, os.scandir, subprocess.Popen.__init__, set(os.supports_fd),
                      set(os.supports_dir_fd))


@pytest.mark.parametrize('reader', impact_recorder.NOT_READERS)
def test_a_reader_whose_reading_does_not_matter(watching, tmp_path, reader):
    (tmp_path / 'a.txt').write_text('x')
    exec(compile('Path("a.txt").read_bytes(); os.listdir(".")',  # noqa: S102 - fixed source
                 '/elsewhere' + reader, 'exec'), {'Path': Path, 'os': os})
    assert watching.records == {}


def test_what_pytest_runs_reads_for_itself(watching, tmp_path):
    (tmp_path / 'a.txt').write_text('x')
    watching.enter(OUTSIDE, A)
    module = compile('open("a.txt").close()', watching.root + A, 'exec')
    exec(compile('exec(module)',  # noqa: S102 - fixed source
                 '/elsewhere' + impact_recorder.NOT_READERS[0], 'exec'), {'module': module})
    assert watching.records[A]['read'] == {'a.txt'}


def test_a_stack_with_neither_is_not_incidental(recorder, monkeypatch):
    monkeypatch.setattr(impact_recorder.sys, '_getframe', lambda depth: None)
    assert recorder.incidental() is False


def test_an_import_reads_and_lists_nothing(watching, tmp_path, monkeypatch):
    (tmp_path / 'package_here').mkdir()
    (tmp_path / 'package_here/__init__.py').write_text('')
    monkeypatch.syspath_prepend(tmp_path)
    importlib.import_module('package_here')
    monkeypatch.delitem(sys.modules, 'package_here')
    assert not watching.records.get(OUTSIDE, {}).get('read') and not watching.records.get(OUTSIDE, {}).get('listed')


def test_what_the_application_reads_while_a_module_is_collected_is_no_modules(watching, tmp_path):
    (tmp_path / 'data.json').write_text('{}')
    source = 'open("data.json").close()\n'
    watching.enter(OUTSIDE, A)
    at(watching, 'app/x.py', source)
    at(watching, 'tests/test_a.py', source)
    assert watching.records[OUTSIDE]['read'] == watching.records[A]['read'] == {'data.json'}
    watching.enter(B, B)   # an import within a running test is that test's
    at(watching, 'app/x.py', source)
    assert watching.records[B]['read'] == {'data.json'}


def test_caches_are_emptied_for_each_module(recorder, monkeypatch):
    monkeypatch.setattr(functools, 'lru_cache', functools.lru_cache)   # put back afterwards
    recorder.watch_caches()
    ours = compiled(recorder, 'app/x.py', '''
@functools.cache
def one(): return object()
@functools.lru_cache
def two(): return object()
@functools.lru_cache(maxsize=2)
def three(): return object()
''')
    theirs = {}
    exec(compile('@functools.cache\ndef f(): return object()\n', '/elsewhere/y.py', 'exec'),  # noqa: S102 - ours
         {'functools': functools}, theirs)
    builtin = functools.lru_cache(len)
    assert builtin('ab') == 2 and three_kept(ours)
    before = [ours[name]() for name in ('one', 'two', 'three')] + [theirs['f']()]
    recorder.enter(A, A)
    after = [ours[name]() for name in ('one', 'two', 'three')] + [theirs['f']()]
    assert [x is y for x, y in zip(before, after)] == [False, False, False, True]
    recorder.enter(SESSION, SESSION)   # a session fixture in the middle of a module's set-up
    assert ours['one']() is after[0]


def test_compiled_templates_are_dropped_for_each_module(recorder, monkeypatch):
    monkeypatch.setattr(jinja2.Environment, '__init__', jinja2.Environment.__init__)   # put back afterwards
    recorder.watch_templates()
    kept, uncached = (jinja2.Environment(loader=jinja2.DictLoader({'x': 'x'}), autoescape=True, cache_size=size)
                      for size in (400, 0))
    first = kept.get_template('x')
    assert kept.get_template('x') is first and uncached.cache is None
    recorder.enter(A, A)
    assert kept.get_template('x') is not first


def test_what_belongs_to_no_module_is_left_out(recorder, monkeypatch):
    scope = compiled(recorder, 'app/x.py', 'def f(a: int): pass\n')
    recorder.started(scope['f'].__annotate__.__code__, 0)
    monkeypatch.setattr(recorder, 'root', impact_recorder.ROOT)
    recorder.started(Recorder.add.__code__, 0)
    assert recorder.records == {}


def three_kept(scope):
    return scope['three'].cache_parameters() == {'maxsize': 2, 'typed': False}


PASSED, FAILED = SimpleNamespace(failed=False), SimpleNamespace(failed=True)


def run_wrapper(hook, *args, report=None):
    """The buckets inside a wrapper hook, which hands on what the hook it wraps returns."""
    running = hook(*args)
    next(running)
    inside = hook.__self__.recorder.code_bucket, hook.__self__.recorder.file_bucket
    with pytest.raises(StopIteration) as stopped:
        running.send(report)
    assert stopped.value.value is report
    return inside


def test_hooks_choose_the_bucket(recorder, request):
    hooks = Hooks(recorder, 'unused')
    module = request.node.getparent(pytest.Module)
    own = module.nodeid
    assert run_wrapper(hooks.pytest_make_collect_report, module, report=PASSED) == (OUTSIDE, own)
    assert run_wrapper(hooks.pytest_make_collect_report, request.session, report=PASSED) == (OUTSIDE, OUTSIDE)
    assert recorder.collected == {own: 0} and recorder.failed == set()
    run_wrapper(hooks.pytest_make_collect_report, module, report=FAILED)
    assert recorder.failed == {own}
    hooks.pytest_runtest_logstart(f'{A}::TestX::test_y[a::b]')
    assert (recorder.code_bucket, recorder.file_bucket) == (A, A)
    assert run_wrapper(hooks.pytest_fixture_setup, SimpleNamespace(scope='session')) == (SESSION, SESSION)
    assert run_wrapper(hooks.pytest_fixture_setup, SimpleNamespace(scope='module')) == (A, A)
    assert (recorder.code_bucket, recorder.file_bucket) == (A, A)


def test_hooks_count_the_tests(recorder):
    hooks = Hooks(recorder, 'unused')
    items = [SimpleNamespace(nodeid=f'{module}::test_{n}') for module, n in ((A, 1), (A, 2), (B, 1))]
    hooks.pytest_collection_modifyitems(SimpleNamespace(args=['tests', f'{B}::test_1']), items)
    assert recorder.collected == {A: 2}   # of B only the named test was collected, so its count says nothing
    for nodeid, when, failed in ((f'{A}::test_1', 'call', False), (f'{A}::test_1', 'teardown', False),
                                 (f'{A}::test_2', 'call', True), ('tests/test_c.py::test_1', 'teardown', False)):
        hooks.pytest_runtest_logreport(SimpleNamespace(nodeid=nodeid, when=when, failed=failed))
    assert recorder.failed == {A}
    assert recorder.finished == {A: {f'{A}::test_1'}}   # test_c ran in another process: this is xdist's controller


def test_the_plugin_registers_its_hooks_only_when_recording(monkeypatch):
    registered = []
    config = SimpleNamespace(pluginmanager=SimpleNamespace(register=lambda *args: registered.append(args)))
    monkeypatch.setattr(impact_recorder, 'RECORDER', None)
    impact_recorder.pytest_configure(config)
    assert registered == []
    monkeypatch.setattr(impact_recorder, 'RECORDER', 'the recorder')
    monkeypatch.setenv('IMPACT_DIR', 'there')
    impact_recorder.pytest_configure(config)
    [(hooks, name)] = registered
    assert (hooks.recorder, hooks.directory, name) == ('the recorder', 'there', 'impact-recorder')


def test_start_and_stop(recorder, monkeypatch, tmp_path):
    opened = open
    monkeypatch.setattr(functools, 'lru_cache', functools.lru_cache)
    f = compiled(recorder, 'app/x.py')['f']
    recorder.start()
    try:
        assert open is not opened
        recorder.enter(A, A)
        f()
        f()
        recorder.enter(B, B)
        f()
        Hooks(recorder, tmp_path).pytest_sessionfinish()
        recorder.enter('tests/test_c.py', 'tests/test_c.py')
        f()
    finally:
        Hooks(recorder, tmp_path / 'deep' / 'out').pytest_unconfigure()
    f()
    assert open is opened and not recorder.on
    assert sys.monitoring.get_tool(3) is None
    [written] = (tmp_path / 'deep' / 'out').iterdir()
    assert written.name == f'{os.getpid()}.jsonl'
    assert [json.loads(line) for line in written.read_text().splitlines()] == [
        {'module': module, 'code': [['app/x.py', 'f']], 'read': [], 'listed': [], 'spawned': []} for module in (A, B)] + [
            {'collected': {}, 'failed': [], 'finished': {}}]


@pytest.mark.parametrize('directory, records', [('out', True), ('', False)])
def test_recording_starts_as_the_plugin_is_imported(monkeypatch, directory, records):
    """Before the application is imported, so its caches and module level are seen."""
    monitoring = Mock(wraps=sys.monitoring, events=sys.monitoring.events, use_tool_id=Mock(),
                      register_callback=Mock(), set_events=Mock())
    monkeypatch.setattr(sys, 'monitoring', monitoring)
    monkeypatch.setattr(functools, 'lru_cache', functools.lru_cache)
    monkeypatch.setenv('IMPACT_DIR', directory)
    loaded = runpy.run_path(impact_recorder.__file__)
    for undo in reversed(loaded['RECORDER'].undo if records else []):
        undo()
    assert (loaded['RECORDER'] is not None) is records
    assert monitoring.use_tool_id.called is records


PROJECT = {
    'lib.py': '''
import functools
import jinja2
from pathlib import Path
HERE = Path(__file__).parent
SETTINGS = (HERE / 'settings.json').read_text()
env = jinja2.Environment(loader=jinja2.FileSystemLoader(HERE / 'tpl'))
def page(): return env.get_template('page.html').render()
@functools.cache
def kept(): return inner()
def inner(): return 1
def connect(): return 1
''',
    'settings.json': '{}',
    'tpl/base.html': '{% block b %}{% endblock %}',
    'tpl/macros.html': '{% macro m() %}x{% endmacro %}',
    'tpl/part.html': 'part',
    'tpl/page.html': '{% extends "base.html" %}{% from "macros.html" import m %}'
                     '{% block b %}{{ m() }}{% include "part.html" %}{% endblock %}',
    'tests/__init__.py': '',
    'tests/conftest.py': '''
import pytest
import lib
@pytest.fixture(scope='session')
def connection(): return lib.connect()
''',
}
MODULE = '''
import os
import pytest
import lib
CASES = os.listdir('tpl')
@pytest.fixture(scope='module')
def shown(): return lib.page()
def test_page(shown, connection): assert shown == 'xpart'
def test_kept(): assert lib.kept() == 1
'''


@pytest.mark.parametrize('workers', [[], ['-n', '2', '--dist', 'loadfile']])
def test_recording_a_project(tmp_path, workers):
    for path, text in {**PROJECT, 'tests/test_a.py': MODULE, 'tests/test_b.py': MODULE}.items():
        (tmp_path / path).parent.mkdir(exist_ok=True)
        (tmp_path / path).write_text(text)
    shutil.copy(impact_recorder.__file__, tmp_path / 'tests')
    (tmp_path / 'pytest.ini').write_text('[pytest]\n')
    done = subprocess.run([sys.executable, '-m', 'pytest', '-q',  # noqa: S603 - on the project above
                           '-p', 'tests.impact_recorder', *workers, 'tests'],
                          cwd=tmp_path, env={'PATH': os.environ['PATH'], 'IMPACT_DIR': 'out'}, capture_output=True,
                          text=True, timeout=50)
    assert done.returncode == 0, done.stdout + done.stderr
    assert '4 passed' in done.stdout and not done.stderr
    records, finished = {}, []
    for file in Path(tmp_path, 'out').glob('*.jsonl'):
        for line in file.read_text().splitlines():
            record = json.loads(line)
            if 'module' not in record:
                assert record['collected'] in ({A: 2, B: 2}, {}) and not record['failed']   # {}: xdist's controller
                finished += [test for tests in record['finished'].values() for test in tests]
                continue
            for kind in impact_recorder.KINDS:
                records.setdefault(record['module'], {}).setdefault(kind, set()).update(map(str, record[kind]))
    alike = [{kind: {str(each).replace(module, '') for each in records[module][kind]} for kind in impact_recorder.KINDS}
             for module in (A, B)]
    assert alike[0] == alike[1]   # though one worker may have run both
    for module in (A, B):
        ran = records[module]['code']
        assert {str([file, name]) for file, name in [
            ('lib.py', 'page'), ('lib.py', 'kept'), ('lib.py', 'inner'), (module, 'shown'), (module, 'test_page'),
            ('tpl/page.html', 'root'), ('tpl/base.html', 'root'), ('tpl/part.html', 'root'),
            ('tpl/macros.html', 'root.<locals>.macro')]} <= ran
        assert str(['lib.py', 'connect']) not in ran and str(['lib.py', '<module>']) not in ran
        assert records[module]['listed'] == {'tpl'}
        assert 'settings.json' not in records[module]['read']
    assert str(['lib.py', 'connect']) in records[SESSION]['code']
    assert 'settings.json' in records[OUTSIDE]['read']
    assert sorted(finished) == [f'{module}::{name}' for module in (A, B) for name in ('test_kept', 'test_page')]


OUTCOMES = '''
import pytest
@pytest.mark.parametrize('n', [1, 2])
def test_n(n): pass
def test_skipped(): pytest.skip('x')
'''


@pytest.mark.parametrize('arguments, passed, failed', [
    (['tests'], {A, 'tests/test_empty.py', 'tests/test_skip.py'},
     {B, 'tests/test_broken.py', 'tests/test_teardown.py'}),
    (['tests/test_a.py', '-k', 'skipped'], set(), set()),
    (['tests/test_a.py', '--deselect', 'tests/test_a.py::test_skipped'], set(), set()),
    (['tests/test_a.py::test_skipped'], set(), set()),
    (['tests/test_a.py'], {A}, set()),
    (['-x', 'tests/test_b.py', 'tests/test_a.py'], set(), {B}),
])
def test_which_modules_passed_whole(tmp_path, arguments, passed, failed):
    (tmp_path / 'tests').mkdir()
    for name, text in {'__init__': '', 'test_a': OUTCOMES, 'test_b': 'def test_b(): assert 0', 'test_broken': 'import nowhere',
                       'test_empty': '', 'test_skip': 'import pytest\npytest.skip("x", allow_module_level=True)',
                       'test_teardown': 'import pytest\n@pytest.fixture\ndef f():\n    yield\n    assert 0\n'
                                        'def test_t(f): pass'}.items():
        (tmp_path / f'tests/{name}.py').write_text(text)
    shutil.copy(impact_recorder.__file__, tmp_path / 'tests')
    (tmp_path / 'pytest.ini').write_text('[pytest]\n')
    subprocess.run([sys.executable, '-m', 'pytest', '-q',  # noqa: S603 - on the project above
                    '-p', 'tests.impact_recorder', '--continue-on-collection-errors',
                    *arguments], cwd=tmp_path, env={'PATH': os.environ['PATH'], 'IMPACT_DIR': 'out'},
                   capture_output=True, timeout=50)
    assert impact_select.merge(tmp_path / 'out')[1:] == (passed, failed)
