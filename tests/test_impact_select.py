"""tests/impact_select.py: which test modules a change selects. Every case is a small real git repository with a map
written by hand, since what matters is what a given diff and a given recording select together."""
import json
import os
import runpy
import subprocess

import pytest

from tests import impact_select as impact

FILES = {
    'app/__init__.py': 'db = 1\n',
    'app/lib.py': '''
        LIMIT = 5
        def used():
            return helper()
        def helper():
            return LIMIT
        def other():
            return 1
        class Thing:
            """A thing."""
            title = 1
            def name(self):
                return self.title
        ''',
    'app/routes.py': '''
        from app.lib import LIMIT, other
        bp = object()
        @bp.route('/a')
        def page():
            return render('page.html')
        ''',
    'app/templates/page.html': '{% include "part.html" %} {{ thing.title }}',
    'app/templates/part.html': 'part',
    'app/data.json': '{}',
    'tests/conftest.py': '',
    'tests/helpers.py': 'def make():\n    return 1\n',
    'tests/test_lib.py': 'from app.lib import used\ndef test_used():\n    used()\n',
    'tests/test_other.py': 'from app.lib import Thing, other\ndef test_other():\n    other()\n',
    'tests/test_page.py': 'def test_page():\n    page()\n',
    'tests/test_sweep.py': 'def test_sweep():\n    pass\n',
    'docs/guide.md': 'words\n',
    'tool.cfg': 'x\n',
}
LIB, OTHER, PAGE, SWEEP = (f'tests/test_{name}.py' for name in ('lib', 'other', 'page', 'sweep'))


def dedent(text):
    lines = text.strip('\n').splitlines()
    margin = min((len(line) - len(line.lstrip()) for line in lines if line.strip()), default=0)
    return '\n'.join(line[margin:] for line in lines) + '\n'


def record(module, code=(), read=(), listed=(), spawned=()):
    return {'module': module, 'code': [list(pair) for pair in code], 'read': list(read), 'listed': list(listed),
            'spawned': list(spawned)}


def recording():
    return {each['module']: each for each in [
        record(LIB, [('app/lib.py', 'used'), ('app/lib.py', 'helper'), ('app/lib.py', 'Thing.name'),
                     ('app/lib.py', '<module>'), (LIB, 'test_used')]),
        record(OTHER, [('app/lib.py', 'other'), (OTHER, 'test_other')]),
        record(PAGE, [('app/routes.py', 'page'), ('app/templates/page.html', 'root'),
                      ('app/templates/part.html', 'root'), ('tests/helpers.py', 'make'), (PAGE, 'test_page')],
               read=['app/data.json']),
        record(SWEEP, [(SWEEP, 'test_sweep')], read=['docs/guide.md'], listed=['app']),
        record(impact.OUTSIDE, [('app/lib.py', '<module>')], listed=['', 'tests']),
        record(impact.SESSION, [('tests/conftest.py', 'app')]),
    ]}


class Checkout:
    def __init__(self, root):
        self.root = root
        self.records = recording()

    def git(self, *args):
        done = subprocess.run(['git', *args], cwd=self.root,  # noqa: S603, S607 - on a repository in tmp_path
                              check=True, capture_output=True, text=True)
        return done.stdout.strip()

    def write(self, path, text):
        path = self.root / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dedent(text) if text.strip() else text)

    def edit(self, path, old, new):
        text = (self.root / path).read_text()
        assert old in text
        (self.root / path).write_text(text.replace(old, new))

    def commit(self):
        self.git('add', '-A')
        self.git('commit', '-qm', 'x')
        return self.git('rev-parse', 'HEAD')

    def map(self, tree=None):
        return impact.Map({'baseline': {'commit': self.first, 'time': 0},
                           'records': [{'tree': tree or self.first, **each} for each in self.records.values()]})

    def selection(self, base=None, tree=None):
        selection = impact.Selection(impact.Repository(), self.map(tree), base or self.first, impact.working_tree())
        selection.chosen = selection.run()
        selection.repository.close()
        return selection

    def chosen(self, **options):
        return self.selection(**options).chosen


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    for name in [name for name in os.environ if name.startswith('GIT_')]:
        monkeypatch.delenv(name)
    for name, value in {'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_AUTHOR_NAME': 'a',
                        'GIT_AUTHOR_EMAIL': 'a@test.example', 'GIT_COMMITTER_NAME': 'a',
                        'GIT_COMMITTER_EMAIL': 'a@test.example'}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.chdir(tmp_path)
    made = Checkout(tmp_path)
    made.git('init', '-qb', 'main')
    for path, text in FILES.items():
        made.write(path, text)
    made.first = made.commit()
    return made


# --- functions --------------------------------------------------------------------------------------------------------

def test_no_change_selects_nothing(checkout):
    assert checkout.chosen() == set()


def test_a_changed_body_selects_the_modules_that_ran_it(checkout):
    checkout.edit('app/lib.py', 'return 1', 'return 2')
    assert checkout.chosen() == {OTHER}


@pytest.mark.parametrize('old, new', [
    ('def other():\n', '# why\n\n\ndef other():\n'),
    ('    """A thing."""\n', '    """Another word for it."""\n'),
    ('def used():', 'import os\ndef used():'),
])
def test_comments_positions_docstrings_and_imports_select_nothing(checkout, old, new):
    checkout.edit('app/lib.py', old, new)
    assert checkout.chosen() == set()


def test_a_nested_function_belongs_to_the_one_around_it(checkout):
    checkout.records[OTHER]['code'].append(['app/lib.py', 'used.<locals>.<lambda>'])
    checkout.edit('app/lib.py', 'return helper()', 'return helper() or 0')
    assert checkout.chosen() == {LIB, OTHER}


def test_a_removed_function_selects_whoever_mentions_it_too(checkout):
    checkout.write('tests/test_sweep.py', 'def test_sweep():\n    patch("app.lib.other")\n')
    base = checkout.commit()
    checkout.edit('app/lib.py', 'def other():\n    return 1\n', '')
    assert checkout.chosen(base=base) == {OTHER, SWEEP}


def test_an_added_function_that_nothing_mentions_selects_nothing(checkout):
    checkout.edit('app/lib.py', 'def other():', 'def brand_new():\n    pass\ndef other():')
    assert checkout.chosen() == set()


def test_an_added_special_method_goes_by_its_class(checkout):
    checkout.write('tests/test_other.py', 'from app.lib import Thing\ndef test_other():\n    Thing()\n')
    base = checkout.commit()
    checkout.edit('app/lib.py', '    def name(self):', '    def __eq__(self, o):\n        return 1\n    def name(self):')
    assert OTHER in checkout.chosen(base=base)


def test_a_function_run_at_import_goes_by_its_name(checkout):
    checkout.records['']['code'].append(['app/lib.py', 'other'])
    checkout.records[OTHER]['code'] = [[OTHER, 'test_other']]
    checkout.edit('app/lib.py', 'return 1', 'return 2')
    assert checkout.chosen() == {OTHER}


def test_a_function_in_a_session_fixture_selects_everything(checkout):
    checkout.records['*']['code'].append(['app/lib.py', 'other'])
    checkout.edit('app/lib.py', 'return 1', 'return 2')
    with pytest.raises(impact.Everything, match='other changed, and a session-scoped fixture runs it'):
        checkout.chosen()


def test_a_name_used_in_a_session_fixture_selects_everything(checkout):
    checkout.records['*']['code'].append(['app/lib.py', 'helper'])
    checkout.edit('app/lib.py', 'LIMIT = 5', 'LIMIT = 6')
    with pytest.raises(impact.Everything, match='uses LIMIT, from app/lib.py, in a session-scoped fixture'):
        checkout.chosen()


def test_a_caller_keeping_a_result_in_a_global_is_followed(checkout):
    """The first module of a worker runs `load`; the next finds `_kept` filled in."""
    checkout.write('app/memo.py', '''
        _kept = None
        def get():
            global _kept
            _kept = _kept or load()
            return _kept
        def load():
            return 1
        ''')
    base = checkout.commit()
    checkout.records[LIB]['code'] += [['app/memo.py', 'get'], ['app/memo.py', 'load']]
    checkout.records[OTHER]['code'] += [['app/memo.py', 'get']]
    checkout.edit('app/memo.py', 'return 1', 'return 2')
    assert checkout.chosen(base=base, tree=base) == {LIB, OTHER}


# --- module level -----------------------------------------------------------------------------------------------------

def test_a_constant_selects_the_functions_that_mention_it(checkout):
    checkout.edit('app/lib.py', 'LIMIT = 5', 'LIMIT = 6')
    assert checkout.chosen() == {LIB}


def test_a_constant_is_followed_through_other_statements(checkout):
    checkout.write('app/more.py', 'from app.lib import LIMIT\nDOUBLE = LIMIT * 2\ndef more():\n    return DOUBLE\n')
    base = checkout.commit()
    checkout.records[OTHER]['code'].append(['app/more.py', 'more'])
    checkout.edit('app/lib.py', 'LIMIT = 5', 'LIMIT = 6')
    assert checkout.chosen(base=base, tree=base) == {LIB, OTHER}


def test_a_class_attribute_selects_functions_templates_and_sql(checkout):
    checkout.write('app/sql.py', 'def rows():\n    return run("SELECT title FROM thing")\n')
    base = checkout.commit()
    checkout.records[OTHER]['code'].append(['app/sql.py', 'rows'])
    checkout.edit('app/lib.py', 'title = 1', 'title = 2')
    assert checkout.chosen(base=base, tree=base) == {LIB, OTHER, PAGE}


def test_a_test_modules_own_module_level_counts(checkout):
    checkout.write('tests/test_sweep.py', 'from app import lib\nCASES = [lib.LIMIT]\n')
    base = checkout.commit()
    checkout.edit('app/lib.py', 'LIMIT = 5', 'LIMIT = 6')
    assert checkout.chosen(base=base) == {LIB, SWEEP}


def test_a_statement_that_binds_nothing_selects_all_that_ran_its_file(checkout):
    checkout.edit('app/lib.py', 'LIMIT = 5', 'LIMIT = 5\nregister(1)')
    assert checkout.chosen() == {LIB, OTHER}


def test_a_statement_that_binds_nothing_in_a_file_no_test_ran_selects_everything(checkout):
    checkout.write('app/lonely.py', 'register(1)\n')
    base = checkout.commit()
    checkout.edit('app/lonely.py', '1', '2')
    with pytest.raises(impact.Everything, match='app/lonely.py changed at module level'):
        checkout.chosen(base=base)


@pytest.mark.parametrize('path', ['app/lonely.py', 'interop/rules.py'])
def test_a_new_file_or_one_outside_the_suite_that_no_test_ran_does_not(checkout, path):
    base = checkout.first
    if path.startswith('interop/'):
        checkout.write(path, 'register(1)\n')
        base = checkout.commit()
    checkout.write(path, 'register(2)\n')
    assert checkout.chosen(base=base) <= {SWEEP}


def test_a_registration_that_mentions_a_changed_name_selects_its_file(checkout):
    checkout.edit('app/routes.py', 'bp = object()', 'bp = object()\nbp.limit(LIMIT)')
    base = checkout.commit()
    checkout.edit('app/lib.py', 'LIMIT = 5', 'LIMIT = 6')
    assert checkout.chosen(base=base) == {LIB, PAGE}


def test_functions_and_classes_under_if_try_and_with_are_functions(checkout):
    told = impact.outline(dedent('''
        if FLAG:
            def one(): pass
        else:
            def one(): return two
        try:
            class C:
                def m(self): pass
        except ImportError:
            def three(): pass
        finally:
            x = 1
        with ctx() as c:
            def four(): pass
        '''))
    assert set(told['functions']) == {'one', 'C.m', 'three', 'four'}
    assert told['functions']['one'][2] == ['two']
    assert [bound for bound, *_ in told['statements']] == [[], ['C'], ['x'], []]
    assert told['statements'][0][2] == ['FLAG']


def test_what_code_mentions():
    told = impact.outline(dedent('''
        from a.b import c as d
        import e.f
        async def g(x):
            from h import i as j
            from . import w
            k.l(m=n, **o)
            p('q.r', 'not a name', 'x/s.html', b'bytes', 'SELECT t FROM u')
        '''))
    assert set(told['functions']['g'][2]) == {'h', 'w', 'i', 'j', 'k', 'l', 'm', 'n', 'o', 'p', 'q', 'r', 's.html', 'SELECT', 't',
                                              'FROM', 'u'}
    assert told['modules'] == ['.', '.w', 'a.b', 'a.b.c', 'e.f', 'h', 'h.i']
    assert told['origins'] == {'d': 'a.b:c', 'e': 'e'}


# --- imports ----------------------------------------------------------------------------------------------------------

def test_a_name_imported_from_elsewhere_selects_the_functions_of_that_file_using_it(checkout):
    """`page` reads the same, and may do something else."""
    checkout.edit('app/routes.py', "render('page.html')", "render('page.html', LIMIT)")
    base = checkout.commit()
    checkout.edit('app/routes.py', 'from app.lib import LIMIT, other', 'from app.limits import LIMIT\nfrom app.lib import other')
    selection = checkout.selection(base=base)
    assert selection.chosen == {PAGE}
    assert dict(selection.why) == {'uses LIMIT, from app/routes.py': {PAGE}}


@pytest.mark.parametrize('new', ['from app.lib import other, LIMIT', 'from app.lib import (\n    LIMIT,\n    other)',
                                 'from .lib import LIMIT, other'])
def test_imports_reordered_or_respelt(checkout, new):
    checkout.edit('app/routes.py', "render('page.html')", "render('page.html', LIMIT)")
    base = checkout.commit()
    checkout.edit('app/routes.py', 'from app.lib import LIMIT, other', new)
    assert checkout.chosen(base=base) == ({PAGE} if '.lib' in new.split()[1][:4] else set())   # respelt: in doubt, more


def test_a_changed_import_reaches_whoever_imports_the_name_from_there(checkout):
    """through a second file, under another name, and by `import *`"""
    checkout.write('app/settings.py', 'from app.lib import LIMIT\n')
    checkout.write('app/between.py', 'from .settings import LIMIT as MOST\n')
    checkout.write('app/end.py', 'from app.between import *\ndef end():\n    return MOST\n')
    base = checkout.commit()
    checkout.records[OTHER]['code'].append(['app/end.py', 'end'])
    checkout.edit('app/settings.py', 'app.lib', 'app.limits')
    assert checkout.chosen(base=base, tree=base) == {OTHER}


@pytest.mark.parametrize('use', ['from app import settings\ndef test_sweep():\n    settings.LIMIT\n',
                                 'import app.settings as s\ndef test_sweep():\n    s.LIMIT\n',
                                 'def test_sweep():\n    patch("app.settings.LIMIT")\n'])
def test_a_changed_import_reaches_whoever_goes_through_the_module(checkout, use):
    checkout.write('app/settings.py', 'from app.lib import LIMIT\n')
    checkout.write(SWEEP, use)
    base = checkout.commit()
    checkout.edit('app/settings.py', 'app.lib', 'app.limits')
    assert checkout.chosen(base=base) == {SWEEP}


def test_the_same_name_in_an_unrelated_file_does_not_count(checkout):
    checkout.write('app/apart.py', 'LIMIT = 1\ndef apart():\n    return LIMIT\n')
    base = checkout.commit()
    checkout.records[OTHER]['code'].append(['app/apart.py', 'apart'])
    checkout.edit('app/lib.py', 'LIMIT = 5', 'LIMIT = 6')
    assert checkout.chosen(base=base, tree=base) == {LIB}


def test_importing_another_module_may_register_something(checkout):
    checkout.write(SWEEP, 'def test_sweep(app):\n    app.url_map.iter_rules()\n')
    checkout.write('app/late.py', 'x = 1\n')
    base = checkout.commit()
    checkout.edit('app/routes.py', 'bp = object()', 'bp = object()\nfrom app import late')
    assert checkout.chosen(base=base) == {SWEEP}


def test_an_import_that_may_fail_is_a_statement(checkout):
    told = impact.outline('try:\n    import x.y\nexcept ImportError:\n    z = None\n')
    assert [bound for bound, *_ in told['statements']] == [['x', 'z']]


@pytest.mark.parametrize('path, module, name', [
    ('app/a/b.py', 'os.path', 'os.path'), ('app/a/b.py', '.c', 'app.a.c'), ('app/a/b.py', '..c', 'app.c'),
    ('app/a/__init__.py', '.c', 'app.a.c'), ('app/a/b.py', '.', 'app.a'),
])
def test_relative_imports(path, module, name):
    assert impact.absolute(path, module) == name


# --- inventories, guards and test files -------------------------------------------------------------------------------

@pytest.mark.parametrize('old, new', [
    ("@bp.route('/a')", "@bp.route('/b')"),
    ('def page():', "def fresh():\n    pass\n@bp.route('/c')\ndef page():"),
])
def test_a_new_or_changed_route_selects_the_modules_that_walk_the_routes(checkout, old, new):
    checkout.write('tests/test_sweep.py', 'def test_sweep(app):\n    app.url_map.iter_rules()\n')
    base = checkout.commit()
    checkout.edit('app/routes.py', old, new)
    assert SWEEP in checkout.chosen(base=base)


def test_a_module_that_read_a_file_is_selected_when_it_changes(checkout):
    checkout.edit('docs/guide.md', 'words', 'other words')
    checkout.edit('app/data.json', '{}', '[]')
    assert checkout.chosen() == {SWEEP, PAGE}


@pytest.mark.parametrize('path', ['app/new.py', 'app/deep/new.json'])
def test_a_new_file_selects_the_modules_that_listed_a_directory_above_it(checkout, path):
    checkout.write(path, 'x = 1\n')
    assert checkout.chosen() == {SWEEP}


def test_pytests_own_listing_does_not_count_but_the_applications_does(checkout):
    checkout.write('tests/new_helper.py', 'x = 1\n')
    checkout.write('extra.json', '{}')
    assert checkout.chosen() == set()
    checkout.records['']['listed'].append('app')
    checkout.write('app/new.json', '{}')
    with pytest.raises(impact.Everything, match='listed app, by a session-scoped fixture or outside any test'):
        checkout.chosen()


def test_a_file_the_application_reads_at_import_selects_everything(checkout):
    checkout.records['']['read'].append('app/data.json')
    checkout.edit('app/data.json', '{}', '[]')
    with pytest.raises(impact.Everything, match='read app/data.json'):
        checkout.chosen()


def test_a_changed_test_module_selects_itself_alone(checkout):
    checkout.edit(OTHER, 'other()', 'used()')
    checkout.edit(SWEEP, 'def test_sweep', 'def used():\n    pass\ndef test_sweep')
    assert checkout.chosen() == {OTHER, SWEEP}


def test_a_changed_test_module_that_others_import_from_is_followed(checkout):
    checkout.write(OTHER, 'from tests.test_lib import case\ndef test_other():\n    case()\n')
    checkout.edit(LIB, 'def test_used', 'def case():\n    return 1\ndef test_used')
    base = checkout.commit()
    checkout.records[OTHER]['code'].append([LIB, 'case'])
    checkout.edit(LIB, 'return 1', 'return 2')
    assert checkout.chosen(base=base, tree=base) == {LIB, OTHER}


def test_a_helper_of_the_tests_is_code_like_any_other(checkout):
    checkout.edit('tests/helpers.py', 'return 1', 'return 2')
    assert checkout.chosen() == {PAGE}


def test_a_new_test_module_and_a_deleted_one(checkout):
    checkout.write('tests/test_new.py', 'def test_new():\n    pass\n')
    (checkout.root / OTHER).unlink()
    assert checkout.chosen() == {'tests/test_new.py'}


def test_a_module_that_starts_programs_is_always_selected_unless_they_are_harmless(checkout):
    checkout.records[SWEEP]['spawned'] = ['python3.14']
    checkout.records[OTHER]['spawned'] = ['ffmpeg']
    selection = checkout.selection()
    assert selection.chosen == {SWEEP}
    assert dict(selection.why) == {'starts other programs': {SWEEP}}


# --- templates --------------------------------------------------------------------------------------------------------

def test_a_template_selects_the_modules_that_rendered_it(checkout):
    checkout.edit('app/templates/part.html', 'part', 'parts')
    assert checkout.chosen() == {PAGE}


def test_a_new_template_selects_those_of_the_same_name_it_may_hide(checkout):
    checkout.write('app/templates/themes/x/part.html', 'mine')
    assert checkout.chosen() == {PAGE, SWEEP}


def test_a_template_newer_than_the_map_goes_by_who_names_it(checkout):
    checkout.write('app/templates/new.html', 'new')
    checkout.write('app/templates/between.html', '{% extends "new.html" %}')
    checkout.edit('app/routes.py', "'page.html'", "'between.html'")
    base = checkout.commit()
    checkout.edit('app/templates/new.html', 'new', 'newer')
    assert checkout.chosen(base=base) == {PAGE}


# --- a map older than BASE --------------------------------------------------------------------------------------------

def test_a_caller_newer_than_the_map_is_followed(checkout):
    checkout.edit('app/routes.py', "render('page.html')", "render('page.html', other())")
    checkout.edit('app/templates/part.html', 'part', '{{ other() }}')
    base = checkout.commit()
    checkout.edit('app/lib.py', 'return 1', 'return 2')
    selection = checkout.selection(base=base)
    assert selection.chosen == {OTHER, PAGE}
    assert selection.why['may call other, from app/lib.py'] == {PAGE}


def test_a_caller_the_map_knows_as_it_is_adds_nothing(checkout):
    """The recording already says who ran `other`; a caller that did not is one that was not asked to."""
    checkout.edit('app/routes.py', "render('page.html')", "render('page.html', other())")
    checkout.edit('app/templates/part.html', 'part', '{{ other() }}')
    base = checkout.commit()
    checkout.edit('app/lib.py', 'return 1', 'return 2')
    assert checkout.chosen(base=base, tree=base) == {OTHER}


def test_uses_the_map_knows_as_they_are_add_nothing(checkout):
    """A template calling a method, and a table holding a function: who got through them to it is on record."""
    checkout.edit('app/templates/part.html', 'part', '{{ thing.name() }}')
    checkout.edit('app/routes.py', 'bp = object()', "bp = object()\nTABLE = {'x': other}")
    base = checkout.commit()
    checkout.edit('app/lib.py', 'return 1', 'return 2')
    checkout.edit('app/lib.py', 'return self.title', 'return self.title or 0')
    assert checkout.chosen(base=base, tree=base) == {LIB, OTHER}


def test_a_test_newer_than_the_map_is_followed(checkout):
    checkout.edit(SWEEP, 'pass', 'pass\ndef test_more():\n    from app.lib import other\n    other()')
    base = checkout.commit()
    checkout.edit('app/lib.py', 'return 1', 'return 2')
    assert checkout.chosen(base=base) == {OTHER, SWEEP}


def test_a_function_newer_than_the_map_is_followed_through_its_callers(checkout):
    checkout.edit('app/lib.py', 'return LIMIT', 'return middle()\ndef middle():\n    return last()\ndef last():\n    return 0')
    base = checkout.commit()
    checkout.edit('app/lib.py', 'return 0', 'return 9')
    assert checkout.chosen(base=base) == {LIB}


# --- everything -------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize('path', ['migrations/versions/a.py', 'config.py', 'pyfedi.py', 'tests/conftest.py',
                                  'requirements.lock', 'requirements-test.txt', 'Dockerfile', 'compose.test.yaml',
                                  'pytest.ini', 'scripts/run_tests.sh', 'app/__init__.py', 'app/extensions.py'])
def test_files_every_test_relies_on_select_everything(checkout, path):
    checkout.write(path, 'changed = 1\n')
    with pytest.raises(impact.Everything, match=f'{path} changed'):
        checkout.chosen()


def test_a_file_no_rule_knows_selects_everything(checkout):
    checkout.edit('tool.cfg', 'x', 'y')
    with pytest.raises(impact.Everything, match='tool.cfg changed, and no rule says'):
        checkout.chosen()


def test_a_file_that_is_not_valid_python_selects_everything(checkout):
    checkout.write('app/broken.py', 'def (:\n')
    with pytest.raises(impact.Everything, match='app/broken.py is not valid Python'):
        checkout.chosen()


def test_an_unchanged_file_that_is_not_valid_python_is_passed_over(checkout):
    checkout.write('app/broken.py', 'def (:\n')
    base = checkout.commit()
    checkout.edit('app/lib.py', 'return 1', 'return 2')
    checkout.edit('app/lib.py', 'LIMIT = 5', 'LIMIT = 6')
    assert checkout.chosen(base=base) == {LIB, OTHER}


def test_a_template_that_is_not_html(checkout):
    checkout.write('app/templates/map.xml', '{{ x }}')
    base = checkout.commit()
    checkout.records[PAGE]['code'].append(['app/templates/map.xml', 'root'])
    checkout.edit('app/templates/map.xml', 'x', 'y')
    assert checkout.chosen(base=base, tree=base) == {PAGE}


# --- the cache of outlines --------------------------------------------------------------------------------------------

def test_outlines_are_kept_and_reused(checkout, tmp_path_factory):
    cache = tmp_path_factory.mktemp('cache') / 'deep' / 'outlines.json'
    first = impact.Repository(cache)
    told = first.outline('HEAD', 'app/lib.py')
    first.outline('HEAD', 'app/templates/page.html')
    first.close()
    assert first.parsed == 2
    again = impact.Repository(cache)
    assert again.outline('HEAD', 'app/lib.py') == told and again.parsed == 0
    again.close()
    kept = json.loads(cache.read_text())
    assert len(kept['outlines']) == 2   # nothing was parsed, so nothing was written


def test_many_files_are_parsed_in_several_processes(checkout, monkeypatch):
    checkout.write('app/broken.py', 'def (:\n')
    checkout.commit()
    one, many = impact.Repository(), impact.Repository()
    one.parse('HEAD')
    monkeypatch.setattr(impact, 'WORTH_A_POOL', 2)
    many.parse('HEAD')
    assert many.outlines == json.loads(json.dumps(one.outlines))
    assert many.outline('HEAD', 'app/broken.py') is None
    assert one.parsed == many.parsed == len(set(one.blobs('HEAD').values()))
    one.close()
    many.close()


@pytest.mark.parametrize('damage', ['', '[]', '{"version": 1}', '{"version": ["other", "other"], "outlines": {"x": 1}}'])
def test_a_damaged_or_foreign_cache_is_ignored(checkout, tmp_path_factory, damage):
    cache = tmp_path_factory.mktemp('cache') / 'outlines.json'
    cache.write_text(damage)
    repository = impact.Repository(cache)
    assert repository.outlines == {}
    repository.close()
    assert cache.read_text() == damage


# --- the command ------------------------------------------------------------------------------------------------------

def recorded(directory, records, failed=(), short=()):
    """A run's recording: every module passed its two tests, but for those that failed and those cut short."""
    directory.mkdir()
    for number, some in enumerate((records[::2], records[1::2])):   # from two processes, which both collect everything
        modules = {each['module'] for each in records} - {impact.OUTSIDE, impact.SESSION}
        outcome = {'collected': dict.fromkeys(modules, 2), 'failed': list(failed) if number else [],
                   'finished': {module: [f'{module}::{number}'] for module in modules if not number or module not in short}}
        (directory / f'{number}.jsonl').write_text(''.join(json.dumps(each) + '\n' for each in [*some, outcome]))
    return str(directory)


@pytest.fixture
def installed(checkout, tmp_path_factory, capsys, monkeypatch):
    """The checkout with its recording installed as the map, from two processes' files."""
    monkeypatch.setattr(impact, 'BASELINE_SHARE', 0.5)
    records = list(checkout.records.values())
    records.append(record(LIB, [('app/lib.py', 'other')], read=['app/data.json']))
    checkout.recordings = tmp_path_factory.mktemp('recordings')
    impact.main(['install', recorded(checkout.recordings / 'first', records), checkout.git('rev-parse', 'HEAD^{tree}')])
    err = capsys.readouterr().err
    assert err.startswith('impact: 4 test modules recorded, which run ') and err.endswith(' of app/: a new baseline\n')
    return checkout


def the_map():
    data = json.loads((impact.store() / 'map.json').read_text())
    return data['baseline'], {each['module']: each for each in data['records']}


def history():
    return [json.loads(line) for line in (impact.store() / 'history.jsonl').read_text().splitlines()]


def test_select_prints_the_modules_and_says_why(installed, capsys):
    installed.edit('app/lib.py', 'return 1', 'return 2')
    impact.main(['select'])
    out, err = capsys.readouterr()
    assert out.splitlines() == [LIB, OTHER]   # both files' records of test_lib count
    assert f'the last baseline was 0.0 days ago at {installed.first[:9]}, 0 commits behind HEAD' in err
    assert '2 of 4 test modules' in err
    assert '    2  ran app/lib.py: other' in err
    told = (installed.root / '.git/test-impact/last-selection.txt').read_text()
    assert told == f'ran app/lib.py: other\n    {LIB}\n    {OTHER}\n'


def test_a_partial_run_updates_the_modules_it_ran(installed, capsys):
    """Its records take the place of the old ones, on its own tree; what runs outside the tests only grows."""
    baseline, before = the_map()
    installed.edit('app/lib.py', 'return 1', 'return used()')
    tree = impact.working_tree()
    run = [record(OTHER, [('app/lib.py', 'other'), ('app/lib.py', 'used'), (OTHER, 'test_other')]),
           record(impact.OUTSIDE, [('app/routes.py', '<module>')], read=['app/data.json'])]
    impact.main(['install', recorded(installed.recordings / 'second', run), tree])
    assert 'impact: 1 test modules recorded, which run ' in (err := capsys.readouterr().err) and 'baseline' not in err
    after_baseline, after = the_map()
    assert after_baseline == baseline
    assert after[OTHER]['tree'] == tree != before[OTHER]['tree']
    assert ['app/lib.py', 'used'] in after[OTHER]['code'] and ['app/lib.py', 'used'] not in before[OTHER]['code']
    assert {name: after[name] for name in (LIB, PAGE, SWEEP)} == {name: before[name] for name in (LIB, PAGE, SWEEP)}
    assert after['']['code'] == [['app/lib.py', '<module>'], ['app/routes.py', '<module>']]
    assert after['']['read'] == ['app/data.json'] and after['']['listed'] == ['', 'tests']
    assert after['*']['code'] == before['*']['code']
    first, second = history()
    assert first['baseline'] and first['new'] == first['passed'] == 4
    assert not second['baseline'] and second['tree'] == tree and second['covered'] < 0.5
    assert [second[key] for key in ('passed', 'new', 'differ', 'gained', 'lost', 'failed')] == [1, 0, 1, 1, 0, []]


def test_after_a_partial_run_only_the_other_modules_are_judged_by_the_older_tree(installed, capsys):
    """routes.page calls `other` since the baseline. test_page has not run since and may do so now; test_sweep has."""
    installed.records[SWEEP]['code'].append(['app/routes.py', 'page'])
    installed.edit('app/routes.py', "render('page.html')", "render('page.html', other())")
    base = installed.commit()
    impact.main(['install', recorded(installed.recordings / 'second', [installed.records[SWEEP]]),
                 installed.git('rev-parse', f'{base}^{{tree}}')])
    installed.edit('app/lib.py', 'return 1', 'return 2')
    capsys.readouterr()
    impact.main(['select', base])
    assert capsys.readouterr().out.splitlines() == [LIB, OTHER, PAGE]


def test_a_function_newer_than_some_records_is_followed_for_those_alone(checkout):
    """test_other's record knows `fresh` and says it does not run it; the others are older than it."""
    checkout.edit('app/routes.py', 'def page(', 'def fresh():\n    return 1\n\n\ndef page(')
    checkout.edit(PAGE, 'def test_page', 'from app import routes\n\n\ndef test_page')
    checkout.edit('app/routes.py', "render('page.html')", "render('page.html', fresh)")
    base = checkout.commit()
    checkout.records[OTHER]['tree'] = base
    checkout.records[OTHER]['code'].append(['app/routes.py', 'page'])
    checkout.records[SWEEP].update(tree=base, code=[['app/routes.py', 'fresh']])
    checkout.edit('app/routes.py', 'return 1', 'return 2')
    selection = checkout.selection(base=base)
    assert selection.why['uses fresh, from app/routes.py'] == {PAGE}
    assert OTHER not in selection.chosen and SWEEP in selection.chosen


def test_a_test_module_changed_since_it_last_ran_is_selected(checkout):
    """Its record is of another module: say it was changed on `main` meanwhile, and only CI ran it."""
    checkout.edit(OTHER, 'other()', 'other() or 1')
    base = checkout.commit()
    selection = checkout.selection(base=base)
    assert selection.why == {'changed since it last ran': {OTHER}}


def test_a_module_that_failed_runs_until_it_passes(installed, capsys):
    tree = impact.working_tree()
    lib = installed.records[LIB]
    impact.main(['install', recorded(installed.recordings / 'second', [lib], failed=[LIB]), tree])
    assert '1 that failed will run every time until they pass' in capsys.readouterr().err
    assert LIB not in the_map()[1] and history()[-1]['failed'] == [LIB]
    impact.main(['select'])
    assert capsys.readouterr().out.splitlines() == [LIB]
    impact.main(['install', recorded(installed.recordings / 'third', [lib]), tree])
    capsys.readouterr()
    impact.main(['select'])
    assert capsys.readouterr().out == ''


def test_a_module_that_did_not_run_whole_keeps_its_record(installed):
    before = the_map()[1]
    records = [record(LIB, [('app/lib.py', 'helper')]), record(OTHER)]
    impact.main(['install', recorded(installed.recordings / 'second', records, short=[LIB]), 'HEAD^{tree}'])
    after = the_map()[1]
    assert after[LIB] == before[LIB] and after[OTHER]['code'] == []


def test_a_baseline_starts_the_map_again(installed, monkeypatch):
    """Only of a module it did not finish is the old record kept, and of one that is gone nothing."""
    before = the_map()[1]
    installed.git('rm', '-q', OTHER)
    tree = impact.working_tree()
    records = [installed.records[LIB], record(PAGE), record(impact.OUTSIDE, [('app/lib.py', 'helper')])]
    monkeypatch.setattr(impact, 'BASELINE_SHARE', 0)
    impact.main(['install', recorded(installed.recordings / 'second', records, short=[PAGE]), tree])
    baseline, after = the_map()
    last = history()[-1]
    assert last['baseline'] and baseline == {'commit': installed.first, 'time': last['time']}
    assert after.keys() == {LIB, PAGE, SWEEP, '', '*'}
    assert after[PAGE] == before[PAGE] and after[SWEEP] == before[SWEEP] and after[LIB]['tree'] == tree
    assert after['']['code'] == [['app/lib.py', 'helper']] and after['']['listed'] == [] == after['*']['code']


def test_a_partial_run_starts_no_map(checkout, tmp_path_factory, capsys):
    impact.store().mkdir()
    directory = recorded(tmp_path_factory.mktemp('x') / 'run', [checkout.records[OTHER]])
    impact.main(['install', directory, 'HEAD^{tree}'])
    assert 'there is no map to add to' in capsys.readouterr().err
    assert not (impact.store() / 'map.json').exists()


def test_after_a_month_without_a_baseline_everything_is_chosen(installed):
    then = the_map()[0]['time']
    assert impact.load_map(now=then + 86400 * impact.BASELINE_DAYS).modules == {LIB, OTHER, PAGE, SWEEP}
    with pytest.raises(impact.Everything, match='the last baseline is 31 days old; after 30 it is time for a new one'):
        impact.load_map(now=then + 86400 * 31)


def test_modules_last_run_on_a_tree_git_has_dropped_run_again(installed, capsys):
    path = impact.store() / 'map.json'
    data = json.loads(path.read_text())
    for each in data['records']:
        if each['module'] in (OTHER, impact.OUTSIDE):
            each['tree'] = '0' * 40
    path.write_text(json.dumps(data))
    impact.main(['select'])
    assert capsys.readouterr().out.splitlines() == [OTHER]


def test_select_with_no_effect_prints_nothing(installed, capsys):
    impact.main(['select', 'HEAD'])
    assert capsys.readouterr().out == ''


def test_select_everything_says_why(installed, capsys):
    installed.edit('tool.cfg', 'x', 'y')
    impact.main(['select'])
    out, err = capsys.readouterr()
    assert out == 'ALL\n' and 'impact: the whole suite: tool.cfg changed' in err


def test_only_the_leading_reasons_are_printed(installed, capsys):
    selection = installed.selection()
    for number in range(5):
        selection.add(f'reason {number}', {LIB})
    capsys.readouterr()
    impact.explain(selection, selection.modules, impact.sys.stderr, limit=2)
    err = capsys.readouterr().err
    assert 'reason 1' in err and 'reason 2' not in err and 'and 3 more reasons' in err


def test_the_working_tree_counts_untracked_files_and_leaves_the_index_alone(checkout):
    checkout.write('app/new.py', 'x = 1\n')
    before = checkout.git('status', '--porcelain')
    tree = impact.working_tree()
    assert 'app/new.py' in checkout.git('ls-tree', '-r', '--name-only', tree)
    assert checkout.git('status', '--porcelain') == before


def test_the_working_tree_of_a_repository_with_no_index(checkout, capsys):
    (checkout.root / '.git/index').unlink()
    impact.main(['tree'])
    assert capsys.readouterr().out.strip() == checkout.git('rev-parse', 'HEAD^{tree}')


def test_as_a_script(checkout, capsys, monkeypatch):
    monkeypatch.setattr(impact.sys, 'argv', ['impact_select.py', 'tree'])
    runpy.run_path(impact.__file__, run_name='__main__')
    assert capsys.readouterr().out.strip() == impact.working_tree()


def test_the_base_is_the_upstream_else_main(checkout):
    checkout.git('checkout', '-qb', 'work')
    checkout.edit('app/lib.py', 'return 1', 'return 2')
    second = checkout.commit()
    assert impact.default_base() == checkout.first
    checkout.git('branch', 'up')
    checkout.git('branch', '-q', '--set-upstream-to=up')
    assert impact.default_base() == second
    checkout.git('branch', '--unset-upstream')
    checkout.git('branch', '-D', 'main')
    with pytest.raises(impact.Everything, match='name a base'):
        impact.default_base()


@pytest.mark.parametrize('content, reason', [
    (None, 'there is no map yet'),
    ('{', 'the map is damaged'),
    ('{"format": 0}', 'of another version'),
])
def test_a_map_that_cannot_be_used_selects_everything(checkout, capsys, content, reason):
    if content is not None:
        impact.store().mkdir()
        (impact.store() / 'map.json').write_text(content)
    impact.main(['select'])
    out, err = capsys.readouterr()
    assert out == 'ALL\n' and reason in err


def test_an_empty_recording_leaves_the_map(installed, tmp_path_factory, capsys):
    before = (impact.store() / 'map.json').read_text()
    impact.main(['install', str(tmp_path_factory.mktemp('empty')), 'HEAD^{tree}'])
    assert 'no test module ran whole' in capsys.readouterr().err
    assert (impact.store() / 'map.json').read_text() == before and len(history()) == 1


def test_the_baselines_age_without_its_commit(checkout):
    old = checkout.map()
    old.baseline['commit'] = '0' * 40
    assert impact.age(old, now=86400 * 1.5) == '1.5 days ago at 000000000, an unknown number of commits behind HEAD'


def test_the_share_of_the_suite(monkeypatch, tmp_path):
    monkeypatch.setattr(impact, '__file__', str(tmp_path / 'x.py'))
    assert impact.share({'a'}) == 'an unknown share'
    (tmp_path / 'shard_times.json').write_text('{"a": 1, "b": 3}')
    assert impact.share({'a', 'unmeasured'}) == '25%'
    (tmp_path / 'shard_times.json').write_text('{}')
    assert impact.share({'a'}) == '0%'


@pytest.mark.parametrize('arguments', [[], ['select', 'a', 'b'], ['install', 'a'], ['tree', 'x'], ['other']])
def test_anything_else_prints_the_usage(arguments):
    with pytest.raises(SystemExit, match='impact_select.py select'):
        impact.main(arguments)


def test_only_tests_look_over_what_is_registered_or_defined(checkout):
    """The application binds URLs through url_map and copies by __dict__, in code nearly every test runs."""
    checkout.edit('app/lib.py', 'def other():\n', 'def bind(app):\n    return app.url_map, app.__dict__\n\n\ndef other():\n')
    checkout.write(SWEEP, 'def test_sweep(app):\n    assert app.url_map\n')
    base = checkout.commit()
    checkout.records[OTHER]['code'].append(['app/lib.py', 'bind'])
    with open('app/routes.py', 'a') as routes:
        routes.write('\n\n@bp.route("/added")\ndef added():\n    return 2\n')
    chosen = checkout.chosen(base=base, tree=f'{base}^{{tree}}')
    assert SWEEP in chosen and OTHER not in chosen
