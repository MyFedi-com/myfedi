"""Chooses the test modules a change affects, from the map tests/impact_recorder.py recorded.

    python3 tests/impact_select.py select [BASE]        # what run_tests.sh --affected runs
    python3 tests/impact_select.py install DIR TREE     # put DIR, recorded by a run of TREE, into the map
    python3 tests/impact_select.py tree                 # the working tree, untracked files included, as a tree id

`select` compares the working tree with BASE and prints the test modules, one per line, ALL for the whole suite, or
nothing; the reasons go to stderr. BASE is where the branch left its upstream, else where it left `main`.

Python is compared function by function, by qualified name:

- A function whose code changed selects the modules that ran it.
- A name changes when what binds it at module level does: an assignment, a function added, removed or run at import, or
  an import that now takes it from elsewhere. It selects the modules that ran a function using that name: in the same
  file, in a file that imports it (and those that import it from there), or beside the module's own name, as in
  `module.name` or patch('package.module.name'). A module-level statement using it passes that on to what it binds.
- What changes in a class body (an attribute, a column, a method added or removed) goes by its name alone, in any
  function or template, since nothing says what an object is.
- A statement that binds nothing selects every module that ran anything in its file.
- Decorators, bare statements and imported modules may register something, so a change in them also selects the modules
  that walk the application's routes or commands.
- Functions that run in a session-scoped fixture, and the files in FULL, select everything.

Other files select the modules that ran them (templates), read them, or listed their directory if they are new or gone.
A module the map does not know, and one that started a program not in HARMLESS_PROGRAMS, is always selected. In doubt
it selects more: CI runs the whole suite on every push, so a miss is caught there, but late.

The map is one for all worktrees, in the common git directory (`test-impact/`): nothing there is ever committed. Every
recorded run puts the modules that passed into it, each with the tree it ran on; a module that failed is taken out, and
so runs every time until it passes. What changed since a module's own tree is followed by name for that module, because
its record does not know what that calls now. A run of more than BASELINE_SHARE of the application is a new baseline:
the map starts again from it. After BASELINE_DAYS without one, `select` chooses everything.
"""
import ast
import fcntl
import functools
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path, PurePosixPath

FULL = re.compile(r'(migrations/|config\.py$|pyfedi\.py$|tests/conftest\.py$|tests/__init__\.py$|pytest\.ini$|'
                  r'requirements[^/]*$|Dockerfile$|compose\.test\.yaml$|\.env\.test$|scripts/run_tests\.sh$|'
                  r'app/__init__\.py$|app/extensions\.py$)')
# Files that change no test's outcome unless a test read or listed them, which the map knows.
INERT = re.compile(r'(docs/|\.github/|interop/|app/static/|app/translations/|tests/|[^/]*\.md$|coverage_floors\.ini$|'
                   r'\.gitignore$|\.gitleaksignore$|ruff\.toml$|package(-lock)?\.json$)')
HARMLESS_PROGRAMS = frozenset({'ffmpeg', 'ffprobe', 'uname'})
# How the suite looks at the application as a whole: these see a registration, and any function, come or go.
WALKS = ('iter_rules', 'view_functions')
REGISTRIES = ('url_map', 'commands')
MEMBERS = ('getmembers', '__dict__')
# The home of REGISTRIES and MEMBERS. Only the tests' own uses of them count: the application binds every URL through
# url_map and copies objects by __dict__, in code nearly every test runs, and neither looks anything over.
LOOKED_OVER = 'what is registered or defined'
SQL = re.compile(r'\b(select|insert|update|delete|from|where|join)\b', re.IGNORECASE)
DOTTED = re.compile(r'[A-Za-z_][\w]*(\.[A-Za-z_]\w*)*')
JINJA = re.compile(r'\{[{%](.*?)[%}]\}', re.DOTALL)
WORD = re.compile(r'[A-Za-z_]\w*')
TEMPLATE = re.compile(r'[\w.-]+\.html')
FUNCTION = (ast.FunctionDef, ast.AsyncFunctionDef)
OUTSIDE, SESSION = '', '*'   # tests/impact_recorder.py's buckets
MAP_FORMAT = 2
KINDS = ('code', 'read', 'listed', 'spawned')
BASELINE_SHARE = 0.98   # of the functions in app/
BASELINE_DAYS = 30
WORTH_A_POOL = 64   # files to parse; starting worker processes costs about as much as parsing this many


def git(*args, **options):
    done = subprocess.run(['git', *args], capture_output=True, check=True, **options)  # noqa: S603, S607 - no shell
    return done.stdout.decode(errors='replace')


# --- what a file says -------------------------------------------------------------------------------------------------

def mentions(*nodes):
    """The names some code uses: variables, attributes, keyword arguments, imports, the file names of templates, and the
    names within strings that are a (dotted) name, such as a patch target, or look like SQL."""
    out = set()
    for node in nodes:
        for n in ast.walk(node):
            if isinstance(n, ast.Name):
                out.add(n.id)
            elif isinstance(n, ast.Attribute):
                out.add(n.attr)
            elif isinstance(n, ast.keyword):
                out.add(n.arg)
            elif isinstance(n, ast.alias):
                out.update((n.name.rsplit('.', 1)[-1], n.asname))
            elif isinstance(n, ast.ImportFrom):
                out.add((n.module or '').rsplit('.', 1)[-1] or None)
            elif isinstance(n, ast.Constant) and isinstance(n.value, str):
                if n.value.endswith('.html'):
                    out.add(PurePosixPath(n.value).name)
                elif DOTTED.fullmatch(n.value) or SQL.search(n.value):
                    out.update(WORD.findall(n.value))
    return out - {None}


def digest(*nodes):
    return hashlib.sha256('\0'.join(map(ast.dump, nodes)).encode()).hexdigest()[:16] if nodes else ''


def bindings(node):
    """{name bound: where from} of an import statement, as `module` or `module:name`; `*` binds '*'."""
    if isinstance(node, ast.Import):
        return {alias.asname or alias.name.split('.')[0]: alias.name if alias.asname else alias.name.split('.')[0]
                for alias in node.names}
    origin = '.' * node.level + (node.module or '')
    return {alias.asname or alias.name: f'{origin}:{alias.name}' for alias in node.names}


def outline(source):
    """What a Python file consists of, as JSON can hold it.

    {'functions': {qualified name: [digest, digest of its decorators, names mentioned, has a `global`]},
     'statements': [[names bound, digest, names mentioned, whether in a class body]],
     'origins': {name an import binds at module level: where from},
     'modules': [every module an import names, at any level]}

    Statements are all code outside functions but imports and docstrings. A class counts as one, of its name, bases and
    decorators, beside those of its body. A nested function is part of the one around it.
    """
    functions, statements, origins = {}, [], {}

    def walk(body, prefix):
        for node in body:
            if isinstance(node, FUNCTION):
                name = prefix + node.name
                same = functions.get(name, ['', '', [], False])   # a property and its setter; the branches of an `if`
                functions[name] = [same[0] + digest(node), same[1] + digest(*node.decorator_list),
                                   sorted(mentions(node) | set(same[2])),
                                   same[3] or any(isinstance(n, ast.Global) for n in ast.walk(node))]
            elif isinstance(node, ast.ClassDef):
                head = [*node.bases, *node.decorator_list, *node.keywords]
                statements.append([[node.name], digest(*head), sorted(mentions(*head)), True])
                walk(node.body, f'{prefix}{node.name}.')
            elif isinstance(node, (ast.If, ast.Try, ast.With)) and any(isinstance(n, (*FUNCTION, ast.ClassDef))
                                                                       for n in ast.walk(node)):
                heads = [n for n in (getattr(node, 'test', None), *getattr(node, 'items', ())) if n is not None]
                if heads:
                    statements.append([[], digest(*heads), sorted(mentions(*heads)), bool(prefix)])
                walk(node.body, prefix)
                for handler in getattr(node, 'handlers', ()):
                    walk(handler.body, prefix)
                walk(getattr(node, 'orelse', ()), prefix)
                walk(getattr(node, 'finalbody', ()), prefix)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                origins.update(bindings(node))
            elif isinstance(node, ast.Pass) or (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)):
                continue
            else:
                bound = {n.id for n in ast.walk(node) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)}
                for n in ast.walk(node):   # try: import x / except ImportError: x = None
                    if isinstance(n, (ast.Import, ast.ImportFrom)):
                        bound |= bindings(n).keys()
                statements.append([sorted(bound), digest(node), sorted(mentions(node)), bool(prefix)])
    tree = ast.parse(source)
    walk(tree.body, '')
    modules = {origin.partition(':')[0] for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
               for origin in ([alias.name for alias in n.names] if isinstance(n, ast.Import)
                              else [*bindings(n).values(), *(value.replace('.:', '.').replace(':', '.') for value in bindings(n).values())])}
    return {'functions': functions, 'statements': statements, 'origins': origins, 'modules': sorted(modules)}


NOTHING = {'functions': {}, 'statements': [], 'origins': {}, 'modules': []}


def module_name(path):
    """app/x/__init__.py and app/x.py as app.x."""
    return path.removesuffix('.py').removesuffix('/__init__').replace('/', '.')


def absolute(path, module):
    """The module an import in `path` names: `..x` within app/a/b.py is app.x."""
    dots = len(module) - len(module.lstrip('.'))
    if not dots:
        return module
    package = path.removesuffix('.py').split('/')[:-dots]
    return '.'.join([*package, *filter(None, [module[dots:]])])


def template_outline(source):
    """The names a template's tags use, and the file names of the templates they include, import or extend."""
    tags = JINJA.findall(source)
    return {'functions': {}, 'words': sorted({word for tag in tags for word in WORD.findall(tag)}
                            | {name for tag in tags for name in TEMPLATE.findall(tag)})}


def outline_of(suffix_and_source):
    """The outline of a file: None when it is not valid Python."""
    suffix, source = suffix_and_source
    if suffix != '.py':
        return template_outline(source)
    try:
        return outline(source)
    except (SyntaxError, ValueError):
        return None


def is_template(path):
    return path.startswith('app/templates/') or path.endswith('.html')


class Repository:
    """Trees and the outlines of their files. An outline is kept by blob id, in memory and in `cache`, so a file is
    parsed once however many trees hold it."""

    def __init__(self, cache=None):
        self.cache = Path(cache) if cache else None
        # another Python may parse, or this file outline, differently
        self.version = [sys.version, hashlib.sha256(Path(__file__).read_bytes()).hexdigest()]
        self.outlines, self.used, self.parsed = {}, set(), 0
        self.reader = None
        if self.cache:
            try:
                kept = json.loads(self.cache.read_text())
                if kept['version'] == self.version:
                    self.outlines = kept['outlines']
            except (OSError, ValueError, KeyError, TypeError):
                pass   # none yet, or a damaged one: it is only a cache

    @functools.cache
    def blobs(self, tree):
        """{path: blob id} of a tree's Python files and templates."""
        out = {}
        for line in git('ls-tree', '-r', '-z', tree).split('\0'):
            meta, _, path = line.partition('\t')
            if (path.endswith('.py') or is_template(path)) and meta.split()[1] == 'blob':
                out[path] = meta.split()[2]
        return out

    def source(self, blob):
        if self.reader is None:
            self.reader = subprocess.Popen(['git', 'cat-file', '--batch'],  # noqa: S607 - a fixed command
                                           stdin=subprocess.PIPE,
                                           stdout=subprocess.PIPE)
        self.reader.stdin.write(blob.encode() + b'\n')
        self.reader.stdin.flush()
        size = int(self.reader.stdout.readline().split()[2])
        return self.reader.stdout.read(size + 1)[:-1].decode(errors='replace')

    @staticmethod
    def key(blob, path):
        return blob + ('.py' if path.endswith('.py') else '')

    def parse(self, tree):
        """Have the outlines of all of a tree's files. The first time that is thousands, so in several processes."""
        missing = {self.key(blob, path): blob for path, blob in self.blobs(tree).items()}
        missing = {key: blob for key, blob in missing.items() if key not in self.outlines}
        sources = [(key[len(blob):], self.source(blob)) for key, blob in missing.items()]
        if len(missing) >= WORTH_A_POOL:
            with ProcessPoolExecutor() as pool:
                outlines = list(pool.map(outline_of, sources, chunksize=16))
        else:
            outlines = map(outline_of, sources)
        self.outlines.update(zip(missing, outlines))
        self.parsed += len(missing)

    def outline(self, tree, path):
        """A file's outline: of nothing when the tree has no such file, None when it is not valid Python."""
        blob = self.blobs(tree).get(path)
        if blob is None:
            return NOTHING
        key = self.key(blob, path)
        self.used.add(key)
        if key not in self.outlines:
            self.parsed += 1
            self.outlines[key] = outline_of((key[len(blob):], self.source(blob)))
        return self.outlines[key]

    def close(self):
        """Keep the outlines this run used; the rest belong to trees that have moved on."""
        if self.reader is not None:
            self.reader.stdin.close()
            self.reader.stdout.close()
            self.reader.wait()
            self.reader = None
        if self.cache and self.parsed:
            write(self.cache, {'version': self.version, 'outlines': {key: self.outlines[key] for key in self.used}})


def write(path, data):
    """Whole or not at all: another worktree may be reading it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent)
    with os.fdopen(handle, 'w') as out:
        json.dump(data, out)
    os.replace(name, path)


# --- the map ----------------------------------------------------------------------------------------------------------

def around(name):
    """The outermost function of a code object's qualified name; a lambda or comprehension belongs to it too."""
    return name.split('.<', 1)[0]


class Map:
    """What the records say, turned round: from what was run, read or listed to the modules that did."""

    def __init__(self, data):
        self.baseline = data['baseline']
        self.on_tree = defaultdict(set)   # tree -> the modules last recorded on it
        self.ran, self.in_file, self.read, self.listed = (defaultdict(set) for _ in range(4))
        self.modules, self.always, self.outside, self.session = set(), set(), set(), set()
        for record in data['records']:
            module = record['module']
            functions = {(path, around(name)) for path, name in record['code']}
            if module == OUTSIDE:
                self.outside |= functions
            elif module == SESSION:
                self.session |= functions
            else:
                self.modules.add(module)
                self.on_tree[record['tree']].add(module)
                if set(record['spawned']) - HARMLESS_PROGRAMS:
                    self.always.add(module)
                for path, name in functions:
                    self.ran[path, name].add(module)
                    if name != '<module>' or is_template(path):   # the first to import a file runs its module code
                        self.in_file[path].add(module)
            for kind, index in (('read', self.read), ('listed', self.listed)):
                for path in record[kind]:
                    index[path].add(module)


def merge(directory):
    """What every process of a run recorded: the record of each bucket, the modules that passed whole, and those that
    failed. A run that was cut short, or that left some of a module's tests out, says neither of that module."""
    merged, collected, finished, failed = {}, {}, defaultdict(set), set()
    for file in sorted(Path(directory).glob('*.jsonl')):
        for line in file.read_text().splitlines():
            record = json.loads(line)
            if 'module' in record:
                into = merged.setdefault(record['module'], {kind: set() for kind in KINDS})
                for kind, values in into.items():
                    values.update(map(tuple, record[kind]) if kind == 'code' else record[kind])
            else:
                collected.update(record['collected'])
                failed.update(record['failed'])
                for module, tests in record['finished'].items():
                    finished[module].update(tests)
    passed = {module for module, count in collected.items() if len(finished[module]) == count} - failed
    return merged, passed, failed


# --- the choice -------------------------------------------------------------------------------------------------------

class Everything(Exception):
    """The whole suite, and why."""


class Selection:
    def __init__(self, repository, the_map, base, head):
        self.repository, self.map, self.base, self.head = repository, the_map, base, head
        self.why = defaultdict(set)   # reason -> modules
        self.tests = {path for path in repository.blobs(head)
                      if path.startswith('tests/') and PurePosixPath(path).name.startswith('test_')
                      and path.endswith('.py')}
        self.within, self.drifted, self.drifted_templates = None, {}, set()   # see `on`

    def on(self, tree, modules):
        """From here on, choose among the modules recorded on `tree`, by what changed since then."""
        now, then = self.repository.blobs(self.head), self.repository.blobs(tree)
        self.within = modules
        self.drifted = self.changed_functions(tree, self.head)
        self.drifted_templates = {path for path, blob in now.items() if is_template(path) and blob != then.get(path)}
        self.add('changed since it last ran', {module for module in modules if now.get(module) != then.get(module)})

    def add(self, reason, modules):
        modules = modules & (self.tests | {OUTSIDE, SESSION})
        if self.within is not None:
            modules &= self.within | {OUTSIDE, SESSION}
        if SESSION in modules or OUTSIDE in modules:
            raise Everything(f'{reason}, by a session-scoped fixture or outside any test')
        if modules:
            self.why[reason] |= modules

    @property
    def modules(self):
        return set().union(*self.why.values())

    def differing(self, one, other):
        return [line.split('\t', 1) for line in
                git('diff', '--name-status', '--no-renames', one, other).splitlines()]

    def changed_functions(self, one, other):
        """The functions of `other` that `one` has not, or has with other code, and whether it has them."""
        blobs, before = self.repository.blobs(other), self.repository.blobs(one)
        out = {}
        for path in blobs:
            if path.endswith('.py') and blobs[path] != before.get(path):
                old = (self.repository.outline(one, path) or NOTHING)['functions']
                new = (self.repository.outline(other, path) or NOTHING)['functions']
                out.update({(path, name): name in old for name in new
                            if name not in old or new[name][0] != old[name][0]})
        return out

    @functools.cached_property
    def uses(self):
        """Who uses what in `head`."""
        return Uses(self.repository, self.head)

    def run(self):
        """The modules to run. Raises Everything."""
        self.repository.parse(self.head)
        self.add('not in the map', self.tests - self.map.modules)
        self.add('starts other programs', self.map.always)
        changed, called, bodies = {}, {}, {}   # (path or None, name) -> the file that changed it; function -> its name
        for status, path in self.differing(self.base, self.head):
            if FULL.match(path):
                raise Everything(f'{path} changed')
            self.file(status, path)
            if path.endswith('.py'):
                # a test module that no other file imports is its own affair
                if path not in self.tests or module_name(path) in self.uses.imported:
                    self.python(status, path, changed, called, bodies)
            elif is_template(path):
                self.template(status, path, changed)
            elif path not in self.map.read and status != 'A' and not INERT.match(path):
                raise Everything(f'{path} changed, and no rule says what depends on it')
        for tree, modules in sorted(self.map.on_tree.items()):
            self.on(tree, modules)
            # Of a function newer than their records, those do not say that the modules did not run it.
            newer = {name: key[0] for key, name in bodies.items() if self.drifted.get(key) is False}
            self.follow({**newer, **changed}, 'uses')
            self.follow(called, 'may call', every=False)
        return self.modules

    def file(self, status, path):
        self.add(f'{path} changed', {path})
        self.add(f'read {path}', self.map.read.get(path, set()))
        if status != 'M':
            for parent in PurePosixPath(path).parents:
                parent = '' if str(parent) == '.' else str(parent)
                listing = self.map.listed.get(parent, set())
                if parent in ('', 'tests') or parent.startswith('tests/'):
                    listing = listing - {OUTSIDE}   # pytest looking for tests
                self.add(f'listed {parent or "the repository"}', listing)

    def template(self, status, path, changed):
        if path not in self.map.in_file:   # newer than the map: go by who names it
            changed.setdefault((None, PurePosixPath(path).name), path)
        self.add(f'rendered {path}', self.map.in_file.get(path, set()))
        if status != 'M':   # it, or the one it hid, is now the one found under its name
            for other, modules in self.map.in_file.items():
                if PurePosixPath(other).name == PurePosixPath(path).name:
                    self.add(f'rendered {other}, of the same name as {path}', modules)

    def python(self, status, path, changed, called, bodies):
        """Select by the functions that changed; collect the names to follow for the rest."""
        old, new = (self.repository.outline(tree, path) for tree in (self.base, self.head))
        if old is None or new is None:
            raise Everything(f'{path} is not valid Python')
        nothing = ['', '', [], False]
        registers = members = False
        names = {}
        for name in sorted(old['functions'].keys() | new['functions'].keys()):
            before, after = (told['functions'].get(name, nothing) for told in (old, new))
            if before[0] == after[0]:
                continue
            key = path, name
            if key in self.map.session:
                raise Everything(f'{path}: {name} changed, and a session-scoped fixture runs it')
            self.add(f'ran {path}: {name}', self.map.ran.get(key, set()))
            called.setdefault(self.name_of(path, name), path)
            if status != 'A':
                bodies[key] = self.name_of(path, name)
            if nothing in (before, after) or key in self.map.outside or key not in self.map.ran:
                names[self.name_of(path, name)] = path
                if '.' in name and name.rsplit('.', 1)[-1].startswith('__'):   # called through its class
                    names[path, name.split('.', 1)[0]] = path
            registers |= before[1] != after[1]
            members |= nothing in (before, after)
        one, other = ({(tuple(bound), code, in_class) for bound, code, _, in_class in told['statements']}
                      for told in (old, new))
        for bound, _, in_class in sorted(one ^ other):
            for name in bound:
                names[None if in_class else path, name] = path
            if not bound:
                registers = True
                modules = self.map.in_file.get(path, set())
                if not modules and status == 'M' and (path.startswith('tests/') or not INERT.match(path)):
                    raise Everything(f'{path} changed at module level, and nothing says what depends on it')
                self.add(f'ran anything in {path}, changed at module level', modules)
        for name, _ in old['origins'].items() ^ new['origins'].items():
            names[path, name] = path
        registers |= old['modules'] != new['modules']
        if status != 'A':   # whoever uses a new file's names has changed too, or did not work before
            for key in names:
                changed.setdefault(key, path)
        if path.startswith('app/'):
            for name in WALKS * registers:
                changed.setdefault((None, name), path)
            for name in REGISTRIES * registers + MEMBERS * members:
                changed.setdefault((LOOKED_OVER, name), path)

    @staticmethod
    def name_of(path, function):
        """What a function is called by: its name in its module, or, for a method, its name on any object."""
        return (None, function.rsplit('.', 1)[-1]) if '.' in function else (path, function)

    def unknown(self, key):
        """Whether the records of the tree at hand cannot say who runs a function: it is newer, or none ever ran it."""
        return key in self.drifted and (not self.drifted[key] or key not in self.map.ran)

    def follow(self, names, verb, every=True):
        """Select by every use of `names`, and by the uses of what module-level statements make of them.

        Without `every`, only by the uses that a changed function's own record can miss: by a function or template the
        map knew with other code, or by a function that keeps results in a global, for which only the first module of a
        worker runs the changed one."""
        todo, seen = list(names.items()), set()
        while todo:
            (home, name), origin = todo.pop()
            if (home, name) in seen:
                continue
            seen.add((home, name))
            reason = f'{verb} {name}, from {origin}'
            for path, function, has_global in self.uses.functions(home, name):
                key = path, function
                if not every and not has_global and key not in self.drifted:
                    continue
                if key in self.map.session:
                    raise Everything(f'{reason}, in a session-scoped fixture ({path}: {function})')
                self.add(reason, self.map.ran.get(key, set()) | {path})
                if key in self.map.outside or self.unknown(key):
                    todo.append((self.name_of(path, function), origin))   # the map cannot say who runs it
            for path in self.uses.templates(home, name):
                if every or path in self.drifted_templates:
                    self.add(reason, self.map.in_file.get(path, set()))
                    if path not in self.map.in_file:
                        todo.append(((None, PurePosixPath(path).name), origin))
            for path, bound, in_class in self.uses.statements(home, name):
                todo.extend(((None if in_class else path, each), origin) for each in bound)
                if every:
                    self.add(reason, {path})   # a test module's own module level
                    if not bound:   # a registration, say
                        self.add(reason, self.map.in_file.get(path, set()))
            todo.extend((user, origin) for user in self.uses.importers(home, name))


class Uses:
    """Where a tree uses a name: `home` is the file whose module level binds it, or None for a name on any object."""

    def __init__(self, repository, tree):
        self.in_functions, self.in_statements, self.in_templates, self.imports = (defaultdict(list) for _ in range(4))
        self.files_naming = defaultdict(set)   # module -> the files that import the module itself
        self.imported = set()
        for path in repository.blobs(tree):
            told = repository.outline(tree, path)
            if told is None:
                continue
            for word in told.get('words', ()):
                self.in_templates[word].append(path)
            for name, (_, _, used, has_global) in told['functions'].items():
                use = path, name, has_global, frozenset(used)
                for word in used:
                    self.in_functions[word].append(use)
            for bound, _, used, in_class in told.get('statements', ()):
                use = path, bound, in_class, frozenset(used)
                for word in used:
                    self.in_statements[word].append(use)
            for local, origin in told.get('origins', {}).items():
                module, _, name = origin.partition(':')
                module = absolute(path, module)
                self.imports[module, name].append((path, local))
                self.files_naming[f'{module}.{name}' if name else module].add(path)
            self.imported.update(absolute(path, module) for module in told.get('modules', ()))

    def concerns(self, home, path, used):
        """Whether a use of a name in `path`, beside the names `used`, may be of the one that `home` binds."""
        if home == LOOKED_OVER:
            return path.startswith('tests/') and path != 'tests/conftest.py'
        return (home is None or path == home or path in self.files_naming[module_name(home)]
                or module_name(home).rsplit('.', 1)[-1] in used)

    def functions(self, home, name):
        return [each[:3] for each in self.in_functions.get(name, ()) if self.concerns(home, each[0], each[3])]

    def statements(self, home, name):
        return [each[:3] for each in self.in_statements.get(name, ()) if self.concerns(home, each[0], each[3])]

    def templates(self, home, name):
        return self.in_templates.get(name, ()) if home is None else ()

    def importers(self, home, name):
        """(file, name there) for each module-level import of the name; of all of them, for `import *`."""
        if home in (None, LOOKED_OVER):
            return []
        module = module_name(home)
        return [*self.imports.get((module, name), ()), *((path, name) for path, _ in self.imports.get((module, '*'), ()))]


# --- the command ------------------------------------------------------------------------------------------------------

def store():
    return Path(git('rev-parse', '--path-format=absolute', '--git-common-dir').strip()) / 'test-impact'


def working_tree():
    """The working tree as git would commit it with everything added, as a tree id. The index is left alone."""
    index = Path(git('rev-parse', '--path-format=absolute', '--git-path', 'index').strip())
    with tempfile.TemporaryDirectory() as directory:
        copy = Path(directory) / 'index'
        if index.exists():
            shutil.copy2(index, copy)
        env = {**os.environ, 'GIT_INDEX_FILE': str(copy)}
        git('add', '--all', ':/', env=env)
        return git('write-tree', env=env).strip()


def default_base():
    for upstream in ('@{upstream}', 'main'):
        try:
            return git('merge-base', 'HEAD', upstream).strip()
        except subprocess.CalledProcessError:
            continue
    raise Everything('there is no upstream branch and no `main` to compare with: name a base')


def functions_of(repository, tree):
    """Every function of the application in `tree`."""
    return {(path, name) for path in repository.blobs(tree) if path.startswith('app/') and path.endswith('.py')
            for name in (repository.outline(tree, path) or NOTHING)['functions']}


def recorded_functions(records):
    return {(path, around(name)) for record in records for path, name in record['code']}


def install(directory, tree):
    """Put a run's recording into the map, or make it the map's new baseline."""
    merged, passed, failed = merge(directory)
    if not passed | failed:
        print(f'impact: no test module ran whole in {directory}; the map stays as it was', file=sys.stderr)
        return
    fresh = {module: {'module': module, 'tree': tree,
                      **{kind: sorted(merged.get(module, {}).get(kind, ())) for kind in KINDS}}
             for module in sorted(passed | {OUTSIDE, SESSION})}
    repository = Repository(store() / 'outlines.json')
    application = functions_of(repository, tree)
    covered = len(application & recorded_functions(fresh.values())) / (len(application) or 1)
    now, commit = int(time.time()), git('rev-parse', 'HEAD').strip()
    store().mkdir(exist_ok=True)
    with (store() / 'lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)   # another worktree's run may be ending too
        try:
            data = read_map()
        except Everything:
            data = None
        baseline = covered > BASELINE_SHARE
        if data is None and not baseline:
            print(f'impact: there is no map to add to, and a run of {covered:.1%} of app/ does not start one',
                  file=sys.stderr)
            return
        old = {record['module']: record for record in data['records']} if data else {}
        if baseline:
            # It says all there is to say of what runs outside the tests. Modules it did not finish keep their records.
            kept = {module: old[module] for module in old if module in repository.blobs(tree)}
        else:
            kept = old
            for bucket in (OUTSIDE, SESSION):
                for kind in KINDS:
                    values = {tuple(each) if kind == 'code' else each for each in old[bucket][kind]}
                    fresh[bucket][kind] = sorted(values.union(fresh[bucket][kind]))
        records = {module: record for module, record in {**kept, **fresh}.items() if module not in failed}
        write(store() / 'map.json', {
            'format': MAP_FORMAT, 'records': list(records.values()),
            'baseline': {'commit': commit, 'time': now} if baseline else data['baseline']})
        known = passed & old.keys()
        ran = {module: tuple(recorded_functions([each[module]]) for each in (old, fresh)) for module in known}
        with (store() / 'history.jsonl').open('a') as history:
            history.write(json.dumps({
                'time': now, 'commit': commit, 'tree': tree, 'baseline': baseline, 'covered': round(covered, 4),
                'passed': len(passed), 'failed': sorted(failed), 'new': len(passed - known),
                # What the map had wrong: the functions these modules run now and did not, and the other way round.
                'differ': sum(before != after for before, after in ran.values()),
                'gained': sum(len(after - before) for before, after in ran.values()),
                'lost': sum(len(before - after) for before, after in ran.values())}) + '\n')
    repository.close()
    print(f'impact: {len(passed)} test modules recorded, which run {covered:.1%} of app/'
          + (': a new baseline' if baseline else ''), file=sys.stderr)
    if failed:
        print(f'impact: {len(failed)} that failed will run every time until they pass', file=sys.stderr)


def read_map():
    path = store() / 'map.json'
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        raise Everything('there is no map yet; a full run records one') from None
    except ValueError:
        raise Everything(f'the map is damaged ({path})') from None
    if data.get('format') != MAP_FORMAT:
        raise Everything('the map is of another version of this script')
    return data


def load_map(now=None):
    data = read_map()
    days = ((time.time() if now is None else now) - data['baseline']['time']) / 86400
    if days > BASELINE_DAYS:
        raise Everything(f'the last baseline is {days:.0f} days old; after {BASELINE_DAYS} it is time for a new one')
    # git drops a tree that was never committed after some weeks. Its modules are then not in the map, and so run.
    there = existing({record['tree'] for record in data['records']})
    data['records'] = [record for record in data['records']
                       if record['tree'] in there or record['module'] in (OUTSIDE, SESSION)]
    return Map(data)


def existing(trees):
    asked = '\n'.join(sorted(trees)).encode()
    return {line.split()[0] for line in git('cat-file', '--batch-check', input=asked).splitlines()
            if line.split()[1] == 'tree'}


def age(the_map, now=None):
    days = ((time.time() if now is None else now) - the_map.baseline['time']) / 86400
    commit = the_map.baseline['commit']
    try:
        behind = git('rev-list', '--count', f'{commit}..HEAD').strip()
    except subprocess.CalledProcessError:
        behind = 'an unknown number of'
    return f'{days:.1f} days ago at {commit[:9]}, {behind} commits behind HEAD'


def share(modules):
    """The part of the suite's measured seconds these modules take."""
    try:
        times = json.loads(Path(__file__).with_name('shard_times.json').read_text())
    except (OSError, ValueError):
        return 'an unknown share'
    return f'{sum(times.get(module, 0) for module in modules) / (sum(times.values()) or 1):.0%}'


def explain(selection, chosen, out, limit=12):
    reasons = sorted(selection.why.items(), key=lambda pair: (-len(pair[1]), pair[0]))
    print(f'impact: {len(chosen)} of {len(selection.tests)} test modules, {share(chosen)} of the suite\'s time',
          file=out)
    for reason, modules in reasons[:limit]:
        print(f'  {len(modules):5}  {reason}', file=out)
    if len(reasons) > limit:
        print(f'         and {len(reasons) - limit} more reasons', file=out)
    path = store() / 'last-selection.txt'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(f'{reason}\n' + ''.join(f'    {module}\n' for module in sorted(modules))
                            for reason, modules in reasons))
    print(f'impact: every reason and its modules: {path}', file=out)


def select(base=None):
    """Print the choice for the working tree against `base`."""
    repository = Repository(store() / 'outlines.json')
    try:
        the_map = load_map()
        print(f'impact: the last baseline was {age(the_map)}', file=sys.stderr)
        base = base or default_base()
        print(f'impact: comparing the working tree with {git("rev-parse", "--short", base).strip()}', file=sys.stderr)
        selection = Selection(repository, the_map, base, working_tree())
        chosen = selection.run()
    except Everything as reason:
        print(f'impact: the whole suite: {reason}', file=sys.stderr)
        print('ALL')
    else:
        explain(selection, chosen, sys.stderr)
        print(*sorted(chosen), sep='\n', end='\n' if chosen else '')
    finally:
        repository.close()


def main(arguments):
    if arguments[:1] == ['select'] and len(arguments) <= 2:
        select(*arguments[1:])
    elif arguments[:1] == ['install'] and len(arguments) == 3:
        install(*arguments[1:])
    elif arguments == ['tree']:
        print(working_tree())
    else:
        raise SystemExit(__doc__.split('\n\n')[1])


if __name__ == '__main__':
    main(sys.argv[1:])
