"""Records what each test module runs and reads: the map tests/impact_select.py chooses a change's tests from.

Loaded with `-p tests.impact_recorder`, with IMPACT_DIR naming the directory to write to; without IMPACT_DIR it does
nothing. Every process writes its own `<pid>.jsonl`, one line per bucket and a last one of the tests collected, finished
and failed. A bucket is a test module's path, OUTSIDE (imports and everything else no test asked for) or SESSION
(session-scoped fixtures, which every module relies on but only the first one to ask sets up). A line holds:

- code: the functions that started, as [file, qualified name]. A compiled Jinja template is such a function too, under
  its template's file name, so includes, parents and macros are in here.
- read: files of the repository opened for reading, other than by an import.
- listed: directories of the repository that were listed: a new file there may change the outcome.
- spawned: programs started ("fork" for a bare fork). What a child process runs is not recorded.

sys.monitoring reports a function's start once per bucket (DISABLE until the next restart), which is what keeps this
cheap. A module is the unit because its fixtures run in whichever of its tests comes first.

A worker runs many modules, and what is memoised for one is not run again for the next. So functools caches made by
this repository's code, Jinja's compiled templates, and linecache, are emptied at every change of module: any module may
be a worker's first, so no test can rely on a warm one.

Left out, as whichever module happens to be there gets it: this file, annotations (Python evaluates a function's once,
for whoever asks first), and all that comes after the last test.

What opens files, lists directories and starts programs is wrapped, wherever a loaded module keeps it. sys.addaudithook
would see those too, but Python calls such a hook for every audited event, `id()` among them, and SQLAlchemy calls that
so often that tests took several times as long. The import system does not go through what is wrapped, so neither
an import's reading of a file nor its listing of a package's directory is taken for a dependency.
"""
import builtins
import functools
import glob
import json
import linecache
import os
import subprocess
import sys
import weakref
from pathlib import Path

import jinja2
import pytest

ROOT = str(Path(__file__).resolve().parent.parent) + os.sep
TOOL = 4   # free: 0 debugger, 1 coverage, 2 profiler, 5 optimizer
OUTSIDE = ''
SESSION = '*'
KINDS = ('code', 'read', 'listed', 'spawned')
# Who reads files without the outcome depending on them: pytest, a test module to import it, and the copy of app/static
# every worker makes itself.
NOT_READERS = tuple(os.sep + os.path.join(*path) for path in (('_pytest', 'assertion', 'rewrite.py'),
                                                              ('tests', 'private_static.py')))


class Watched:
    """A built-in function that also notes how it is called. An object, not a function: kept as a class's attribute it
    must not turn into a method, which a built-in does not either."""

    def __init__(self, original, note):
        functools.update_wrapper(self, original)   # first: it copies the attributes of a Watched, too
        self.original, self.note = original, note

    def __call__(self, *args, **kwargs):
        self.note(*args, **kwargs)
        return self.original(*args, **kwargs)


class Recorder:
    """The records of one process: what ran, was read, listed or started, by bucket. `start` it before the application
    is imported, move it between buckets with `enter`, and `stop` it to undo the wrapping and write the records."""

    def __init__(self, root=ROOT, tool=TOOL):
        self.root, self.tool = root, tool
        self.records = {}
        self.code_bucket = self.file_bucket = OUTSIDE
        self.caches, self.environments = weakref.WeakSet(), weakref.WeakSet()
        self.on = False
        self.undo = []
        self.collected, self.finished, self.failed = {}, {}, set()   # test module -> how many tests; which; modules

    def add(self, bucket, kind, value):
        record = self.records.get(bucket)
        if record is None:
            record = self.records[bucket] = {each: set() for each in KINDS}
        record[kind].add(value)

    def started(self, code, _offset):
        """sys.monitoring's PY_START."""
        if code.co_filename.startswith(self.root) and code.co_name != '__annotate__' and code.co_filename != __file__:
            self.add(self.code_bucket, 'code', (code.co_filename[len(self.root):], code.co_qualname))
        return sys.monitoring.DISABLE

    def inside(self, path):
        """`path` relative to the repository ('' for its root), or None when it is elsewhere or no path at all."""
        try:
            path = os.path.normpath(os.path.join(os.getcwd(), os.fsdecode(path)))
        except (TypeError, OSError):   # a file descriptor; a working directory that is gone
            return None
        return path[len(self.root):] if (path + os.sep).startswith(self.root) else None

    def opened(self, file, mode='r', *_, **__):
        """The next four are the notes of the Watched functions, so each takes the arguments of the one it watches."""
        if self.on and not set(mode) & set('wax+') and not self.incidental():
            self.add_path('read', file)

    def os_opened(self, path, flags, *_, **__):
        if self.on and not flags & (os.O_WRONLY | os.O_RDWR):
            self.add_path('listed' if flags & os.O_DIRECTORY else 'read', path)

    def listed(self, path='.'):
        if self.on and not self.incidental():
            self.add_path('listed', '.' if path is None else path)

    def spawned(self, program):
        if self.on:
            self.add(self.file_bucket, 'spawned', os.path.basename(os.fsdecode(program)))

    def watch(self):
        """Put a Watched in the place of each function, in every loaded module that took it by name."""
        watched = {id(original): Watched(original, note) for original, note in (
            (builtins.open, self.opened), (os.open, self.os_opened), (os.listdir, self.listed),
            (os.scandir, self.listed), (os.fork, lambda: self.spawned('fork')),
            (os.posix_spawn, lambda path, *_, **__: self.spawned(path)), (os.system, lambda _: self.spawned('sh')))}
        places = [module for name, module in list(sys.modules.items())
                  if name not in ('_io', 'posix') and 'importlib' not in name and hasattr(module, '__dict__')]
        for place in [*places, *(each for each in vars(glob).values() if isinstance(each, type))]:
            for name, value in list(vars(place).items()):
                new = watched.get(id(value.__func__ if isinstance(value, staticmethod) else value))
                if new is not None:
                    self.undo.append(functools.partial(setattr, place, name, value))
                    setattr(place, name, new)
        for supported in (os.supports_dir_fd, os.supports_fd):   # asked by identity, by shutil.rmtree among others
            added = {new for new in watched.values() if new.original in supported}
            supported |= added
            self.undo.append(functools.partial(supported.difference_update, added))
        start = subprocess.Popen.__init__

        @functools.wraps(start)
        def init(popen, args, *rest, **options):
            single = isinstance(args, (str, bytes, os.PathLike))
            self.spawned('sh' if options.get('shell') else options.get('executable') or (args if single else args[0]))
            start(popen, args, *rest, **options)
        subprocess.Popen.__init__ = init
        self.undo.append(functools.partial(setattr, subprocess.Popen, '__init__', start))

    def incidental(self):
        """Whether one of NOT_READERS does this, itself or through a library, and not the repository's code that it
        runs: pytest is also what runs a test module's own module level."""
        frame = sys._getframe(3)
        while frame is not None:
            name = frame.f_code.co_filename
            if name.endswith(NOT_READERS):
                return True
            if name.startswith(self.root):
                return False
            frame = frame.f_back
        return False

    def add_path(self, kind, path):
        path = self.inside(path)
        if path is not None and '__pycache__' not in path:
            self.add(OUTSIDE if self.application_loading() else self.file_bucket, kind, path)

    def application_loading(self):
        """Whether an application module's own module level is running, while a test module is collected: what it reads
        is no more that test module's than any other's, which merely was not the first to import it."""
        if self.code_bucket != OUTSIDE:
            return False
        frame = sys._getframe(4)
        while frame is not None:
            code = frame.f_code
            if code.co_name == '<module>' and code.co_filename.startswith(self.root) \
                    and not code.co_filename.startswith(self.root + 'tests' + os.sep):
                return True
            frame = frame.f_back
        return False

    def enter(self, code_bucket, file_bucket):
        """What happens from now on belongs to these buckets."""
        if (code_bucket, file_bucket) != (self.code_bucket, self.file_bucket):
            if file_bucket not in (self.file_bucket, OUTSIDE, SESSION):
                self.forget()
            self.code_bucket, self.file_bucket = code_bucket, file_bucket
            sys.monitoring.restart_events()

    def forget(self):
        """Empty what is memoised, so the next module runs it again (see the file header)."""
        linecache.clearcache()
        for cached in list(self.caches):
            cached.cache_clear()
        for environment in list(self.environments):
            if environment.cache is not None:   # cache_size=0
                environment.cache.clear()

    def watch_caches(self):
        """Have functools.lru_cache (and functools.cache, which calls it) note the caches this repository makes."""
        original = functools.lru_cache

        @functools.wraps(original)
        def lru_cache(maxsize=128, typed=False):
            made = original(maxsize, typed)
            if callable(maxsize):   # @lru_cache with no brackets
                return self.noted(made)
            return lambda function: self.noted(made(function))

        functools.lru_cache = lru_cache

    def watch_templates(self):
        """Note the Jinja environments, each of which keeps its compiled templates."""
        original = jinja2.Environment.__init__

        @functools.wraps(original)
        def init(environment, *args, **options):
            original(environment, *args, **options)
            self.environments.add(environment)
        jinja2.Environment.__init__ = init
        self.undo.append(functools.partial(setattr, jinja2.Environment, '__init__', original))

    def noted(self, cached):
        code = getattr(cached.__wrapped__, '__code__', None)
        if code is not None and code.co_filename.startswith(self.root):
            self.caches.add(cached)
        return cached

    def start(self):
        self.on = True
        self.watch_caches()
        self.watch_templates()
        self.watch()
        sys.monitoring.use_tool_id(self.tool, 'impact')
        sys.monitoring.register_callback(self.tool, sys.monitoring.events.PY_START, self.started)
        sys.monitoring.set_events(self.tool, sys.monitoring.events.PY_START)

    def pause(self):
        self.on = False
        sys.monitoring.set_events(self.tool, 0)

    def stop(self, directory):
        """Write the records. Events stop first: they would report the interpreter's shutdown, its globals gone."""
        self.pause()
        while self.undo:
            self.undo.pop()()
        sys.monitoring.free_tool_id(self.tool)
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / f'{os.getpid()}.jsonl').open('w') as out:
            for bucket, record in self.records.items():
                out.write(json.dumps({'module': bucket, **{kind: sorted(record[kind]) for kind in KINDS}}) + '\n')
            out.write(json.dumps({'collected': self.collected, 'failed': sorted(self.failed),
                                  'finished': {module: sorted(tests) for module, tests in self.finished.items()}}) + '\n')


class Hooks:
    """The pytest plugin, registered only in a recording run."""

    def __init__(self, recorder, directory):
        self.recorder, self.directory = recorder, directory

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_make_collect_report(self, collector):
        """Collecting a module imports it, and with it whatever is not imported yet. That code is no one module's, but
        the files its own module-level statements read (a list to parametrize over) are its dependencies."""
        before = self.recorder.code_bucket, self.recorder.file_bucket
        module = collector.nodeid.split('::', 1)[0] if isinstance(collector, pytest.Module) else OUTSIDE
        self.recorder.enter(OUTSIDE, module)
        try:
            report = yield
        finally:
            self.recorder.enter(*before)
        if report.failed:
            self.recorder.failed.add(collector.nodeid.split('::', 1)[0])
        elif module:
            self.recorder.collected.setdefault(module, 0)
        return report

    @pytest.hookimpl(tryfirst=True)
    def pytest_collection_modifyitems(self, config, items):
        """Count each module's tests before -k, -m and the like leave some out. Of a module named with one of its tests
        only that test is here, so how many it has stays unknown."""
        for item in items:
            module = item.nodeid.split('::', 1)[0]
            self.recorder.collected[module] = self.recorder.collected.get(module, 0) + 1
        for argument in config.args:
            if '::' in argument:
                self.recorder.collected.pop(argument.split('::', 1)[0], None)

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_logreport(self, report):
        module = report.nodeid.split('::', 1)[0]
        if report.failed:
            self.recorder.failed.add(module)
        # With xdist the controller hears of every test too, but only the worker that ran it has the recording, which is
        # lost if that worker crashes. The controller collects nothing.
        if report.when == 'teardown' and module in self.recorder.collected:
            self.recorder.finished.setdefault(module, set()).add(report.nodeid)

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_fixture_setup(self, fixturedef):
        before = self.recorder.code_bucket, self.recorder.file_bucket
        if fixturedef.scope in ('session', 'package'):
            self.recorder.enter(SESSION, SESSION)
        try:
            return (yield)
        finally:
            self.recorder.enter(*before)

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_logstart(self, nodeid):
        module = nodeid.split('::', 1)[0]
        self.recorder.enter(module, module)

    @pytest.hookimpl(tryfirst=True)
    def pytest_sessionfinish(self):
        """The run's own bookkeeping follows, which would be put down to the worker's last module."""
        self.recorder.pause()

    @pytest.hookimpl(tryfirst=True)
    def pytest_unconfigure(self):
        self.recorder.stop(self.directory)


def pytest_configure(config):
    if RECORDER is not None:
        config.pluginmanager.register(Hooks(RECORDER, os.environ['IMPACT_DIR']), 'impact-recorder')


RECORDER = None
if os.environ.get('IMPACT_DIR'):   # at import, before the application is imported and makes its caches
    RECORDER = Recorder()
    RECORDER.start()
