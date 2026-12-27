"""The source of every module under app/, read and parsed once per worker, for the many tests that sweep it for a
pattern: parsing it all takes seconds.

Callers must treat the trees as read-only: every test in the worker shares them, so a change to a node would leak
into the next sweep. A sweep that needs to change a tree parses its own copy.
"""
import ast
import functools
import pathlib

APP = pathlib.Path(__file__).resolve().parent.parent / 'app'


@functools.cache
def app_files() -> tuple[tuple[pathlib.Path, str], ...]:
    """(path, source text) for every *.py under app/ except __pycache__, sorted by path."""
    return tuple((path, path.read_text(encoding='utf8'))
                 for path in sorted(APP.rglob('*.py'))
                 if '__pycache__' not in path.parts)


@functools.cache
def app_trees() -> tuple[tuple[pathlib.Path, str, ast.Module], ...]:
    """(path, source text, parsed tree) for the same files as app_files()."""
    return tuple((path, source, ast.parse(source)) for path, source in app_files())
