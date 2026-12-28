"""Whether a peer server can read a document we serve, by the types it deserializes it into. They are in
tests/fixtures/ap_contracts/<server>.json with the versions read: Lemmy's extracted from its source by
interop/rust_models.py, the other peers' written by hand in interop/<server>_rules.py.

`check(document, 'Person', contract)` answers (refusals, losses), each naming its path (`$.publicKey.owner: missing`):
- a refusal makes the peer's parse fail, so it drops the whole document or activity;
- a loss is a field read with `deserialize_skip_error`, whose bad value the peer silently drops, keeping the rest.

The rules are serde_json's, as the derive reads the attributes: an Option field may be missing or null; `one_or_many`
takes an array or a single value; `one` takes a value or an array of exactly one; an untagged enum takes the first
variant the value parses as; unknown fields are ignored. A date needs an offset, as chrono requires.
"""
import json
import re
from functools import cache
from pathlib import Path

CONTRACTS = Path(__file__).parent / 'fixtures' / 'ap_contracts'
URL_TYPES = {'Url', 'DbUrl', 'ObjectId', 'CollectionId'}
INTEGERS = {'i8': 2 ** 7, 'i16': 2 ** 15, 'i32': 2 ** 31, 'i64': 2 ** 63, 'u8': 2 ** 8, 'u16': 2 ** 16, 'u32': 2 ** 32,
            'u64': 2 ** 64, 'usize': 2 ** 64}
SCHEME = re.compile(r'^[A-Za-z][A-Za-z0-9+.-]*:')
DATETIME = re.compile(r'^\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}:\d{2}(\.\d+)?([Zz]|[+-]\d{2}:?\d{2})$')


class Incomplete(ValueError):
    """The contract names a type it does not define."""


@cache
def contract(server: str) -> dict:
    return json.loads((CONTRACTS / f'{server}.json').read_text())


def split(kind: str) -> tuple[str, list[str]]:
    """`Option<Vec<Url>>` as ('Option', ['Vec<Url>']); `[T;1]` as ('Array1', ['T'])."""
    if kind.startswith('['):
        inner, _, size = kind[1:-1].rpartition(';')
        return f'Array{size}', [inner]
    if '<' not in kind:
        return kind, []
    name, inner = kind[:kind.index('<')], kind[kind.index('<') + 1:-1]
    arguments, depth, current = [], 0, ''
    for char in inner:
        depth += {'<': 1, '[': 1, '(': 1, '>': -1, ']': -1, ')': -1}.get(char, 0)
        if char == ',' and depth == 0:
            arguments.append(current)
            current = ''
        else:
            current += char
    return name, arguments + [current]


def _url(value) -> str | None:
    if not isinstance(value, str):
        return f'not a URL string: {json.dumps(value)[:60]}'
    if not SCHEME.match(value) or (value.lower().startswith(('http:', 'https:')) and
                                   not re.match(r'^https?://[^/?#\s]+', value, re.IGNORECASE)):
        return f'not an absolute URL: {value[:60]!r}'
    return None


def _primitive(value, name: str) -> str | None | bool:
    """A primitive's problem, None when it is fine, False when name is not a primitive."""
    if name in URL_TYPES:
        return _url(value)
    if name == 'String':
        return None if isinstance(value, str) else f'not a string: {json.dumps(value)[:60]}'
    if name == 'DateTime':
        return None if isinstance(value, str) and DATETIME.match(value) else \
            f'not an RFC 3339 date with an offset: {json.dumps(value)[:60]}'
    if name == 'bool':
        return None if isinstance(value, bool) else f'not a boolean: {json.dumps(value)[:60]}'
    if name in INTEGERS:
        size = INTEGERS[name]
        low = -size if name.startswith('i') else 0
        good = isinstance(value, int) and not isinstance(value, bool) and low <= value < size
        return None if good else f'not an {name}: {json.dumps(value)[:60]}'
    if name in ('f32', 'f64'):
        return None if isinstance(value, (int, float)) and not isinstance(value, bool) else \
            f'not a number: {json.dumps(value)[:60]}'
    if name == 'Value':
        return None
    if name == '()':
        return None if value is None else f'not null: {json.dumps(value)[:60]}'
    return False


RESOLVE = ' resolve'   # where `bound` carries check()'s resolver: no type name has a space


def check(value, kind: str, model: dict, path: str = '$', bound: dict | None = None, resolve=None
          ) -> tuple[list[str], list[str]]:
    """(refusals, losses) for value read as kind. `resolve(url, path)`, when given, names the type of the document a
    reference at `path` leads to, or None when the peer does not fetch that reference or the URL is unknown: an
    `ObjectId<ApubPerson>` it fetches must lead to the document its `objects` entry names, or to one of that union's
    variants, as the peer refuses one that does not."""
    bound = dict(bound or {}, **({RESOLVE: resolve} if resolve else {}))
    kind = bound.get(kind, kind)
    name, arguments = split(kind)
    problem = _primitive(value, name)
    if problem is None and name == 'ObjectId' and bound.get(RESOLVE):
        return _dereferenced(value, arguments[0], model, path, bound[RESOLVE]), []
    if problem is not False:
        return ([f'{path}: {problem}'] if problem else []), []
    if name == 'Option':
        return ([], []) if value is None else check(value, arguments[0], model, path, bound)
    if name == 'Box':
        return check(value, arguments[0], model, path, bound)
    if name in ('Map', 'HashMap', 'BTreeMap'):
        if not isinstance(value, dict):
            return [f'{path}: not an object: {json.dumps(value)[:60]}'], []
        key_kind, value_kind = arguments
        keys = [f'{path}: key {key!r}: {problem}' for key in value
                if (problem := _primitive(key, split(key_kind)[0])) and key_kind != 'String']
        found = _all([check(item, value_kind, model, f'{path}.{key}', bound) for key, item in value.items()])
        return keys + found[0], found[1]
    if name == 'Vec' or name.startswith('Array'):
        if not isinstance(value, list):
            return [f'{path}: not an array: {json.dumps(value)[:60]}'], []
        if name.startswith('Array') and len(value) != int(name[5:]):
            return [f'{path}: an array of {len(value)}, not of exactly {name[5:]}'], []
        return _all([check(item, arguments[0], model, f'{path}[{i}]', bound) for i, item in enumerate(value)])
    types = model['types']
    if name not in types:
        raise Incomplete(f'{model["server"]} contract has no type {name} (at {path})')
    declared = types[name]
    inner = dict(bound, **dict(zip(declared.get('parameters', []), arguments)))
    if declared['kind'] == 'newtype':
        return check(value, declared['type'], model, path, inner)
    if declared['kind'] == 'struct':
        return _struct(value, declared['fields'], model, path, inner, name)
    return _enum(value, declared, model, path, inner, name)


def _dereferenced(url: str, target: str, model: dict, path: str, resolve) -> list[str]:
    """The refusal when `url` leads to a document of another type than the peer expects there."""
    expected, found = model['objects'].get(target), resolve(url, path)
    if expected is None or found is None or found in _kinds(expected, model):
        return []
    return [f'{path}: {url} is a {found}, not a {expected} ({target})']


def _kinds(kind: str, model: dict) -> set[str]:
    """kind, and every type an untagged union of it can hold."""
    declared = model['types'].get(kind, {})
    if declared.get('kind') != 'enum' or not declared['untagged']:
        return {kind}
    return {kind} | {inner for variant in declared['variants'] if 'type' in variant
                     for inner in _kinds(re.sub(r'^Box<(.*)>$', r'\1', variant['type']), model)}


def _all(results: list[tuple[list[str], list[str]]]) -> tuple[list[str], list[str]]:
    return [r for result in results for r in result[0]], [loss for result in results for loss in result[1]]


def _struct(value, fields: list[dict], model: dict, path: str, bound: dict, name: str) -> tuple[list, list]:
    """check() for a struct's fields. A flattened field of any keys and values refuses nothing, so it is skipped; one of
    another type is not modelled here, and its contract is refused as incomplete rather than passed unchecked."""
    if not isinstance(value, dict):
        return [f'{path}: not an object (a {name}): {json.dumps(value)[:60]}'], []
    refusals, losses = [], []
    for field in fields:
        if field['flatten']:
            if field['type'] not in ('Map<String,Value>', 'HashMap<String,Value>', 'BTreeMap<String,Value>'):
                raise Incomplete(f'{name}.{field["key"]} flattens a {field["type"]}, which is not checked (at {path})')
            continue
        where = f"{path}.{field['key']}"
        present = [key for key in [field['key']] + field['aliases'] if key in value]
        if not present:
            if field['required']:
                refusals.append(f'{where}: missing')
            continue
        found = _field(value[present[0]], field, model, where, bound)
        if field['with'] == 'skip_error':
            losses += found[0] + found[1]
        else:
            refusals += found[0]
            losses += found[1]
    return refusals, losses


def _field(value, field: dict, model: dict, where: str, bound: dict) -> tuple[list, list]:
    """check() for one field, through the helper its `with` attribute names."""
    kind, helper = field['type'], field['with']
    if helper == 'not_present':
        return ([] if value is None else [f'{where}: must not be present']), []
    if helper in ('one_or_many', 'one'):
        name, arguments = split(bound.get(kind, kind))
        if name == 'Option':
            if value is None:
                return [], []
            name, arguments = split(arguments[0])
        if isinstance(value, list):
            if helper == 'one' and len(value) != 1:
                return [f'{where}: an array of {len(value)}, not one value or an array of one'], []
            return _all([check(item, arguments[0], model, f'{where}[{i}]', bound) for i, item in enumerate(value)])
        return check(value, arguments[0], model, where, bound)
    return check(value, kind, model, where, bound)


def _enum(value, declared: dict, model: dict, path: str, bound: dict, name: str) -> tuple[list, list]:
    """check() for an enum; a value that fits no variant is reported against the one it came closest to."""
    if not declared['untagged']:
        values = [variant['value'] for variant in declared['variants']]
        return ([] if value in values else [f'{path}: {json.dumps(value)[:60]} is not one of {values} ({name})']), []
    tried = []
    for variant in declared['variants']:
        if 'value' in variant:
            result = ([] if value == variant['value'] else [f'{path}: not {variant["value"]!r}']), []
        elif 'type' in variant:
            result = check(value, variant['type'], model, path, bound)
        else:
            result = _struct(value, variant['fields'], model, path, bound, variant['name'])
        if not result[0]:
            return result
        tried.append((variant['name'], result[0]))
    closest = min(tried, key=lambda attempt: len(attempt[1]))
    return [f'{path}: matches no variant of {name}; closest, {closest[0]}: ' + '; '.join(closest[1][:5])], []
