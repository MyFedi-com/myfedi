"""Read lemmy-js-client's TypeScript types (its npm package's `dist/types/*.d.ts`, which ts-rs writes from Lemmy's Rust
structs) into a JSON contract (tests/fixtures/lemmy_v4_models.json) for Lemmy's API v4.
tests/lemmy_v4_contract.py checks the API's answers against it.

    python3 -m interop.apps.ts_models <dist/types dir> '<library version>' <RootType>... \
        > tests/fixtures/lemmy_v4_models.json

ts-rs writes four shapes, each kept as its kind:
- an object, `{ key: T; other?: T; }`: 'optional' records a `?`, which Lemmy's server leaves out when it has no value
  (serde's skip_serializing_none); a field without one is required, and no field takes a null;
- a string union, `"a" | "b"`: an enum of those values;
- a tagged union, `({ type_: "post"; } & PostView) | ...`: the tag's name and each value's type;
- an alias, `type PostId = number`, or a generic, `PagedResponse<T> = {...}`, whose parameters are kept.
Only what the roots reach is kept."""
import json
import os
import re
import sys

DECLARATION = re.compile(r'export\s+type\s+(\w+)\s*(?:<([^>]*)>)?\s*=\s*(.*?);\s*$', re.DOTALL)
FIELD = re.compile(r'(\w+)(\?)?\s*:\s*')
VARIANT = re.compile(r'\(\s*\{\s*(\w+)\s*:\s*"([^"]+)"\s*;?\s*\}\s*&\s*(\w+)\s*\)')
PRIMITIVES = {'string', 'number', 'boolean', 'Map'}


def _uncommented(source: str) -> str:
    """The source without its comments and imports."""
    source = re.sub(r'/\*.*?\*/', '', source, flags=re.DOTALL)
    source = re.sub(r'(?m)^\s*//.*$', '', source)
    return re.sub(r'(?m)^\s*import\s.*$', '', source)


def _normal(kind: str) -> str:
    """A type expression with its spacing gone, an index signature (`{ [key in string]: string; }`) as Map."""
    kind = re.sub(r'\{\s*\[\s*\w+\s+in\s+\w+\s*\]\s*\??\s*:\s*[^;}]+;?\s*\}', 'Map', kind)
    return re.sub(r'\s+', '', kind)


def _fields(body: str) -> list[dict]:
    """`{ key: T; other?: T; }`'s fields, a field's type running to the `;` at its own depth."""
    inner, fields, i = body.strip()[1:-1], [], 0
    while True:
        match = FIELD.search(inner, i)
        if match is None:
            return fields
        depth, j = 0, match.end()
        while j < len(inner) and not (inner[j] == ';' and depth == 0):
            depth += {'<': 1, '{': 1, '(': 1, '>': -1, '}': -1, ')': -1}.get(inner[j], 0)
            j += 1
        fields.append({'key': match.group(1), 'type': _normal(inner[match.end():j]),
                       'optional': match.group(2) == '?'})
        i = j + 1


def parse(name: str, parameters: str | None, body: str) -> dict:
    """One type declaration as a model of its kind."""
    body = body.strip()
    model: dict = {'params': [part.strip() for part in parameters.split(',')]} if parameters else {}
    variants = VARIANT.findall(body)
    if variants:
        model.update(kind='tagged', tag=variants[0][0], variants={value: kind for _, value, kind in variants})
    elif re.fullmatch(r'"[^"]*"(\s*\|\s*"[^"]*")*', body):
        model.update(kind='enum', values=re.findall(r'"([^"]*)"', body))
    elif name == 'LemmyErrorType':   # `{ error: "x"; } | { error: "y"; message: string; }`: the codes it names
        model.update(kind='enum', values=re.findall(r'error:\s*"([^"]+)"', body))
    elif body.startswith('{'):
        model.update(kind='object', fields=_fields(body))
    else:
        model.update(kind='alias', type=_normal(body))
    return model


def read(directory: str) -> dict:
    """Every type the package declares, by name."""
    types = {}
    for file_name in sorted(os.listdir(directory)):
        if not file_name.endswith('.d.ts'):
            continue
        with open(os.path.join(directory, file_name), encoding='utf-8') as source:
            for match in DECLARATION.finditer(_uncommented(source.read())):
                types[match.group(1)] = parse(*match.groups())
    return types


def _named(model: dict) -> list[str]:
    """The type names a model refers to."""
    expressions = [field['type'] for field in model.get('fields', [])] + list(model.get('variants', {}).values())
    expressions += [model['type']] if 'type' in model else []
    return [word for expression in expressions for word in re.findall(r'\w+', expression)]


def reached(types: dict, roots: list[str]) -> dict:
    """The types `roots` reach through their fields', variants' and aliases' types."""
    kept, todo = {}, list(roots)
    while todo:
        name = todo.pop()
        if name in kept or name not in types:
            continue
        kept[name] = types[name]
        todo += _named(types[name])
    return kept


if __name__ == '__main__':
    directory, version, roots = sys.argv[1], sys.argv[2], sys.argv[3:]
    json.dump({'library': version, 'roots': roots, 'types': reached(read(directory), roots)}, sys.stdout, indent=1,
              sort_keys=True)
    print()
