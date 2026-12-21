"""app/'s import cycles are a ratchet: they only shrink (tests/import_graph.py draws the graph and says what an edge is).

415 of 516 modules used to be one cycle, so nothing in the code said what depends on what. Most of it came from modules
taking `db` and the other shared objects from `app`, whose `__init__` imports every blueprint; they are in
app/extensions.py now. The numbers below are what is left. Lower them when a change shrinks a cycle; never raise one:
import the module you need from a lower layer, or move what you need down to one.
"""
import ast
import re
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

import app as app_pkg
from app import extensions
from tests.import_graph import cycles, import_graph, main

# every import, those inside functions too: the modules in the largest cycle, and in any
LARGEST = 122
IN_CYCLES = 207
# the imports that run when a module loads
LARGEST_AT_LOAD = 14
IN_CYCLES_AT_LOAD = 108

# The application factory is what the process entry points build the app with; nothing else may import `app` itself.
FACTORY_USERS = {'app.mastodon.streaming.asgi'}
SHARED = ['db', 'cache', 'celery', 'limiter', 'login', 'mail', 'migrate', 'babel', 'bootstrap', 'compress', 'oauth',
          'app_bcrypt', 'get_locale', 'rate_limit_key', 'shaped_memo_name', 'memo_shape', 'redis_client',
          'state_redis_client', 'onion_redis_client', 'httpx_client', 'get_ip_address']
REBOUND = ['redis_client', 'state_redis_client', 'onion_redis_client', 'httpx_client', 'get_ip_address']


@pytest.mark.parametrize('inside_functions, largest, total', [(True, LARGEST, IN_CYCLES),
                                                              (False, LARGEST_AT_LOAD, IN_CYCLES_AT_LOAD)],
                         ids=['every import', 'imports at load'])
def test_the_import_cycles_only_shrink(inside_functions, largest, total):
    found = cycles(import_graph(inside_functions))
    sizes = [len(group) for group in found]
    advice = 'run `python -m tests.import_graph` to see what joins them'
    assert max(sizes, default=0) <= largest, f'the largest import cycle grew to {max(sizes)} modules; {advice}'
    assert sum(sizes) <= total, f'{sum(sizes)} modules are in import cycles, more than the {total} allowed; {advice}'


def test_only_an_entry_point_imports_the_app_package_itself():
    """`from app import db` in a module of app/ puts it in a cycle with every blueprint: app.extensions has db."""
    users = {module for module, imported in import_graph().items() if 'app' in imported}
    assert users == FACTORY_USERS


def test_the_shared_objects_module_reaches_no_cycle():
    graph = import_graph()
    reached, pending = set(), ['app.extensions']
    while pending:
        for module in graph[pending.pop()] - reached:
            reached.add(module)
            pending.append(module)
    assert reached & {'app', 'app.extensions', *(m for group in cycles(graph) for m in group)} == set()


@pytest.mark.parametrize('name', SHARED)
def test_app_offers_each_shared_object_itself(app, name):
    assert getattr(app_pkg, name) is getattr(extensions, name)
    assert getattr(extensions, name) is not None


@pytest.mark.parametrize('name', REBOUND)
def test_replacing_a_shared_object_on_app_replaces_it_everywhere(monkeypatch, name):
    before, double = getattr(extensions, name), object()
    with monkeypatch.context() as patched:
        patched.setattr(f'app.{name}', double)
        assert getattr(extensions, name) is double
        assert getattr(app_pkg, name) is double
    assert getattr(extensions, name) is before
    assert name not in vars(app_pkg)   # no second copy left to go stale


@pytest.mark.parametrize('name', REBOUND)
def test_mock_patch_on_app_reaches_the_shared_object_and_is_undone(name):
    """mock.patch undoes itself by deleting the attribute first, which is why the names can be deleted."""
    before = getattr(extensions, name)
    with patch(f'app.{name}') as double:
        assert getattr(extensions, name) is double
    assert getattr(extensions, name) is before


def test_no_test_patches_one_with_create():
    """With create=True, mock.patch deletes the name and never puts it back: the shared object would be gone for every
    later test of the worker. The names always exist, so it is never needed."""
    creating = re.compile(rf"""patch(?:\.object)?\(\s*(?:['"]app\.|\w+,\s*['"])(?:{'|'.join(REBOUND)})['"][^()]*\bcreate=True""")
    option = 'create' + '=True)'   # in two parts, or this file would be found too
    assert creating.search(f"patch('app.redis_client', {option}")
    assert creating.search(f"patch.object(app_pkg, 'httpx_client',\n    new=1, {option}")
    assert not creating.search("patch('app.redis_client')")
    found = [path.name for path in sorted(Path(__file__).parent.rglob('*.py')) if creating.search(path.read_text())]
    assert found == []


def _graph(inside_functions=True, **files):
    """The graph of a small tree: dotted names with `__` for the dots, a trailing `_` for a package."""
    return import_graph(inside_functions, [(name.rstrip('_').replace('__', '.'), name.endswith('_'), ast.parse(source))
                                           for name, source in files.items()])


def test_an_edge_is_the_module_an_import_names():
    graph = _graph(app_='from app import a', app__a='import app.pkg.b as b, os\nfrom flask import g',
                   app__pkg_='from .b import x\nfrom . import b', app__pkg__b='from ..a import y\nfrom app import db')
    assert graph == {'app': {'app.a'}, 'app.a': {'app.pkg.b'}, 'app.pkg': {'app.pkg.b'}, 'app.pkg.b': {'app.a', 'app'}}


def test_imports_inside_functions_count_only_when_asked():
    files = {'app_': '', 'app__a': 'def f():\n    from app import b\nclass C:\n    import app.c',
             'app__b': '', 'app__c': ''}
    assert _graph(**files)['app.a'] == {'app.b', 'app.c'}
    assert _graph(False, **files)['app.a'] == {'app.c'}


def test_cycles_are_the_groups_that_reach_each_other_largest_first():
    graph = {'a': {'b'}, 'b': {'c'}, 'c': {'a', 'd'}, 'd': {'e'}, 'e': {'d'}, 'f': {'a', 'g'}, 'g': set()}
    assert cycles(graph) == [{'a', 'b', 'c'}, {'d', 'e'}]
    assert cycles({'a': {'b'}, 'b': set()}) == []


def test_the_report_names_the_modules_of_the_largest_cycle(capsys):
    main()
    printed = capsys.readouterr().out
    assert printed.startswith(f'every import: {len(import_graph())} modules, cycles of [')
    assert 'imports at load: ' in printed


def test_app_is_still_a_plain_package():
    assert sys.modules['app'] is app_pkg and app_pkg.__name__ == 'app' and extensions.celery.main == 'app'
