"""The fast JSON library is meteorjson, not orjson.

orjson up to 3.13.0, with no fixed release, writes past its output buffer while serializing (PYSEC-2026-4404 and -4406),
reads a released memoryview (PYSEC-2026-4405) and gives a parsed object's value to another key whose hash collides
(PYSEC-2026-4403). meteorjson is a drop-in fork with those fixed.
"""
import ast
import json
from pathlib import Path

import pytest

from app import utils
from app.admin import routes as admin_routes
from app.post import util as post_util
from app.shared.tasks import maintenance

ROOT = Path(__file__).resolve().parent.parent
USERS = [utils, admin_routes, post_util, maintenance]

# Two keys with one hash in orjson's key cache
KEY_A = bytes.fromhex('e8beac3920044b3e2d41412cf481ad9c6162636465666768696a6b6c6d6e6f70').decode()
KEY_B = bytes.fromhex('e9beac3920044b3e2c41412cf481ad9c6162636465666768696a6b6c6d6e6f70').decode()


def test_no_python_file_imports_orjson():
    importers = []
    for path in [*ROOT.glob('*.py'), *(ROOT / 'app').rglob('*.py'), *(ROOT / 'tests').rglob('*.py')]:
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
            names = [alias.name for alias in node.names] if isinstance(node, ast.Import) else \
                [node.module or ''] if isinstance(node, ast.ImportFrom) else []
            if any(name.split('.')[0] == 'orjson' for name in names):
                importers.append(str(path.relative_to(ROOT)))
    assert importers == []


@pytest.mark.parametrize('name', ['requirements.txt', 'requirements.lock', 'requirements-test.txt',
                                  'requirements-test.lock'])
def test_orjson_is_not_installed_by_any_requirement(name):
    """Nor by a dependency of one: the lock names every package the image installs."""
    lines = (ROOT / name).read_text(encoding='utf-8').splitlines()
    assert [line for line in lines if line.startswith('orjson')] == []


@pytest.mark.parametrize('module', USERS, ids=lambda module: module.__name__)
def test_every_user_of_the_library_has_the_fork(module):
    assert module.orjson.__name__ == 'meteorjson'


@pytest.mark.parametrize('module', USERS, ids=lambda module: module.__name__)
def test_keys_with_one_hash_stay_two_keys(module):
    both = {KEY_A: 1, KEY_B: 2}
    assert module.orjson.loads(json.dumps(both)) == both
    # nor does a key cached by one document stand in for another's
    assert module.orjson.loads(json.dumps({KEY_A: 1})) == {KEY_A: 1}
    assert module.orjson.loads(json.dumps({KEY_B: 2})) == {KEY_B: 2}


def test_a_released_view_is_refused():
    view = memoryview(bytearray(b'[1]'))
    view.release()
    with pytest.raises(utils.orjson.JSONDecodeError):
        utils.orjson.loads(view)


@pytest.mark.parametrize('value', [
    ['a' * 1000] + [-9223372036854775807] * 200,
    ('\x01' * 700, '"' * 700) + (-1.2345678901234567e-300,) * 200,
    [[['b' * 1023, [[[[[[[[]]]]]]]]]]],
], ids=['strings-then-integers', 'escapes-then-floats', 'nested-arrays'])
def test_a_response_holds_what_it_was_given(app, value):
    """The shapes that overran orjson's buffer, through the API's own response helper."""
    with app.test_request_context('/'):
        assert json.loads(utils.orjson_response(value).data) == json.loads(json.dumps(value))
