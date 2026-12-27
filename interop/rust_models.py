"""Read the serde types a Rust ActivityPub server deserializes incoming documents into, from its own source, into a JSON
contract (tests/fixtures/ap_contracts/<server>.json). tests/ap_peer_contract.py checks our documents against it.

    python3 -m interop.rust_models <server> <name>=<version>=<source dir>... > tests/fixtures/ap_contracts/<server>.json

The first source is the server's own; later ones (its ActivityPub library, the kinds crate) only supply the types the
first one names and does not define. For Lemmy 0.19:

    python3 -m interop.rust_models lemmy lemmy=0.19.22=<lemmy>/crates/apub/src \\
        lemmy_routes=0.19.22=<lemmy>/crates/routes/src activitypub_federation=0.5.12=<crate>/src \\
        activitystreams-kinds=0.3.0=<crate>/src roots=Webfinger,NodeInfoWellKnown,NodeInfo

`roots=` names types the server reads outside its own ActivityPub source (Lemmy reads a peer's WebFinger with the
library's type, and its NodeInfo with lemmy_routes' in src/scheduled_tasks.rs); they are taken from the later sources.

Kept, per type, is what serde_json does with a document, the way serde's derive reads the attributes:
- a struct's fields under their JSON names (`rename_all`, `rename`, `alias`); a field is required unless it is an
  Option without `deserialize_with`, or has `default` (or its struct has), or is `flatten`ed; a helper named in
  `deserialize_with` is kept as `with` (`one_or_many`, `one`, `skip_error`, `not_present`), since it changes the shapes
  accepted;
- a tuple struct of one field (or `transparent`) as its inner type;
- an enum's variants: unit ones as the strings they read (`rename`, `rename_all`), `untagged` ones as the type each
  variant holds, tried in order; the kinds crate's `kind!(PersonType, Person)` is an enum of one unit variant;
- generic parameters, for the checker to bind (`IdOrNestedObject<T>`).
Unknown fields are ignored by serde unless `deny_unknown_fields`, which is kept. `objects` maps each `impl Object` (and
`impl Collection`) to its `type Kind`: the document a server fetches for an `ObjectId<ApubPerson>`. `#[cfg(test)]`
modules are skipped, and so is a type that does not derive Deserialize. A construct the contract cannot express (an
externally tagged enum with data, an unknown `deserialize_with` helper) stops the read with an error rather than a
guess."""
import json
import os
import re
import sys

ITEM = re.compile(r'((?:#\[[^\]]*(?:\[[^\]]*\][^\]]*)*\]\s*)*)pub(?:\([a-z]+\))?\s+(struct|enum)\s+(\w+)\s*(<[^{(;]*?>)?\s*'
                  r'(?:where[^{;]*)?([{(;])')
KIND = re.compile(r'\bkind!\(\s*(\w+)\s*,\s*(\w+)\s*\)')
IMPL_KIND = re.compile(r'impl\s+(?:<[^>]*>\s*)?(?:Object|Collection)\s+for\s+(\w+)\s*\{.*?type\s+Kind\s*=\s*(\w+)',
                       re.DOTALL)
ATTRIBUTE = re.compile(r'#\[([^\]]*(?:\[[^\]]*\][^\]]*)*)\]')
HELPERS = {'deserialize_one_or_many': 'one_or_many', 'deserialize_one': 'one', 'deserialize_skip_error': 'skip_error',
           'deserialize_not_present': 'not_present'}


class Unsupported(ValueError):
    """A construct the contract cannot express faithfully."""


def _scan(source: str) -> tuple[str, str]:
    """source without its comments, and the same text with every string and char literal's contents blanked (equal
    length, so an index into one is an index into the other) for matching brackets."""
    kept, masked, index = [], [], 0
    while index < len(source):
        char, rest = source[index], source[index:index + 2]
        if rest == '//':
            index = source.find('\n', index) % (len(source) + 1)
            continue
        if rest == '/*':
            index = source.index('*/', index) + 2
            continue
        raw = re.match(r'b?r(#*)"', source[index:index + 8]) if char in 'rb' and (
            index == 0 or not (source[index - 1].isalnum() or source[index - 1] == '_')) else None
        if raw:
            end = source.index('"' + raw.group(1), index + raw.end()) + 1 + len(raw.group(1))
        elif char == '"':
            end = index + 1
            while source[end] != '"':
                end += 2 if source[end] == '\\' else 1
            end += 1
        elif char == "'" and (literal := re.match(r"'(?:\\.|[^\\'])'", source[index:index + 4])):
            end = index + literal.end()
        else:
            kept.append(char)
            masked.append(char)
            index += 1
            continue
        kept.append(source[index:end])
        masked.append(source[index] + ' ' * (end - index - 2) + source[end - 1])
        index = end
    return ''.join(kept), ''.join(masked)


def _closing(masked: str, start: int) -> int:
    """The index just past the bracket matching masked[start] (text with its literals blanked, _scan)."""
    pairs = {'{': '}', '(': ')', '[': ']', '<': '>'}
    opening, depth = masked[start], 0
    for index in range(start, len(masked)):
        if masked[index] == opening:
            depth += 1
        elif masked[index] == pairs[opening]:
            depth -= 1
            if depth == 0:
                return index + 1
    raise Unsupported(f'unbalanced {opening} at {start}')


def _without_tests(source: str) -> tuple[str, str]:
    """source and its masked twin, without the `#[cfg(test)]` modules."""
    source, masked = _scan(source)
    for match in reversed(list(re.finditer(r'#\[cfg\(test\)\]\s*mod\s+\w+\s*\{', masked))):
        end = _closing(masked, match.end() - 1)
        source, masked = source[:match.start()] + source[end:], masked[:match.start()] + masked[end:]
    return source, masked


def _split(body: str) -> list[str]:
    """body's parts at the commas outside every bracket."""
    parts, depth, current = [], 0, ''
    for char in body:
        depth += {'<': 1, '(': 1, '[': 1, '{': 1, '>': -1, ')': -1, ']': -1, '}': -1}.get(char, 0)
        if char == ',' and depth == 0:
            parts.append(current)
            current = ''
        else:
            current += char
    return [part.strip() for part in parts + [current] if part.strip()]


def _serde(attributes: str) -> dict:
    """The `#[serde(...)]` settings among attributes: {'rename': 'type', 'default': True, ...}."""
    settings = {}
    for attribute in ATTRIBUTE.findall(attributes):
        attribute = attribute.strip()
        if not attribute.startswith('serde('):
            continue
        for part in _split(attribute[len('serde('):-1]):
            key, _, value = part.partition('=')
            settings.setdefault(key.strip(), []).append(value.strip().strip('"') if value else True)
    return {key: values[0] if len(values) == 1 else values for key, values in settings.items()}


def _derives_deserialize(attributes: str) -> bool:
    """Whether a type is one serde reads. The rest never see an incoming document and are left out."""
    return any(re.search(r'\bDeserialize\b', a) for a in ATTRIBUTE.findall(attributes) if a.startswith('derive'))


def _renamed(name: str, rule: str | None) -> str:
    """A name under serde's `rename_all` rule. A rule no server here uses is refused rather than guessed."""
    if rule is None:
        return name
    if rule == 'camelCase':
        head, *rest = name.split('_')
        return head + ''.join(word[:1].upper() + word[1:] for word in rest)
    if rule == 'lowercase':
        return name.lower()
    if rule == 'snake_case':
        return re.sub(r'(?<!^)([A-Z])', r'_\1', name).lower()
    raise Unsupported(f'rename_all = "{rule}"')


def _type(text: str) -> str:
    """A type expression without whitespace and `crate::`, so that the same type always compares equal."""
    return re.sub(r'\s+', '', text).replace('crate::', '')


def _field(part: str, rule: str | None, where: str, defaulted: bool = False) -> dict:
    """One struct field as a contract field; {} for one serde skips. Unsupported for a `deserialize_with` helper
    HELPERS does not know, since it may change the shapes accepted."""
    match = re.fullmatch(r'((?:#\[.*?\]\s*)*)(?:pub(?:\([a-z]+\))?\s+)?(?:r#)?(\w+)\s*:\s*(.+)', part, re.DOTALL)
    if not match:
        raise Unsupported(f'{where}: field {part!r}')
    serde, name, kind = _serde(match.group(1)), match.group(2), _type(match.group(3))
    if serde.get('skip') or serde.get('skip_deserializing'):
        return {}
    helper = serde.get('deserialize_with')
    if helper is not None and helper not in HELPERS:
        raise Unsupported(f'{where}: deserialize_with = "{helper}"')
    flatten = bool(serde.get('flatten'))
    optional = kind.startswith('Option<') and helper is None
    aliases = serde.get('alias', [])
    return {'key': serde.get('rename', _renamed(name, rule)), 'aliases': aliases if isinstance(aliases, list) else
            [aliases], 'type': kind, 'required': not (optional or defaulted or 'default' in serde or flatten),
            'with': HELPERS.get(helper), 'flatten': flatten}


def _variant(part: str, rule: str | None, untagged: bool, where: str) -> dict:
    """One enum variant: the string a unit variant reads, or the type an untagged one holds. Unsupported for a variant
    with data in a tagged enum."""
    match = re.fullmatch(r'((?:#\[.*?\]\s*)*)(\w+)\s*(\(.*\)|\{.*\})?', part, re.DOTALL)
    if not match:
        raise Unsupported(f'{where}: variant {part!r}')
    serde, name, data = _serde(match.group(1)), match.group(2), match.group(3)
    if data is None:
        return {'name': name, 'value': serde.get('rename', _renamed(name, rule) if rule else name)}
    if not untagged:
        raise Unsupported(f'{where}: externally tagged variant {name}')
    if data.startswith('{'):
        return {'name': name, 'fields': [f for f in (_field(p, rule, where) for p in _split(data[1:-1])) if f]}
    inner = _split(data[1:-1])
    if len(inner) != 1:
        raise Unsupported(f'{where}: tuple variant {name}')
    return {'name': name, 'type': _type(re.sub(r'^pub(\([a-z]+\))?\s+', '', inner[0]))}


def parse_source(source: str, where: str) -> tuple[dict, dict]:
    """The deserializable types one Rust file defines, and its `impl Object`s' Kinds."""
    source, masked = _without_tests(source)
    types, position = {}, 0
    for match in KIND.finditer(masked):
        types[match.group(1)] = {'kind': 'enum', 'untagged': False, 'variants': [
            {'name': match.group(2), 'value': match.group(2)}], 'source': where}
    while match := ITEM.search(masked, position):
        item, name, generics, opener = match.group(2, 3, 4, 5)
        attributes = source[match.start(1):match.end(1)]   # not masked: the attributes' strings count
        end = match.end() if opener == ';' else _closing(masked, match.end() - 1)
        position = end
        if not _derives_deserialize(attributes):
            continue
        line = f'{where}:{source.count(chr(10), 0, match.start(3)) + 1}'
        serde, body = _serde(attributes), source[match.end():end - 1]
        parameters = [p.split(':')[0].strip() for p in _split(generics[1:-1])] if generics else []
        model = {'source': line}
        if parameters:
            model['parameters'] = parameters
        if item == 'struct' and opener == '{' and not serde.get('transparent'):
            model.update(kind='struct', fields=[f for f in (_field(p, serde.get('rename_all'), line, 'default' in serde)
                                                            for p in _split(body)) if f],
                         deny_unknown=bool(serde.get('deny_unknown_fields')))
        elif item == 'struct':
            inner = [p for p in _split(body) if not p.startswith('PhantomData')]
            if opener == '{':
                inner = [re.sub(r'^(?:pub(?:\([a-z]+\))?\s+)?\w+\s*:', '', p) for p in inner]
            if len(inner) != 1:
                raise Unsupported(f'{line}: struct {name} is not a newtype')
            model.update(kind='newtype', type=_type(re.sub(r'^pub(\([a-z]+\))?\s+', '', inner[0])))
        else:
            untagged = bool(serde.get('untagged'))
            model.update(kind='enum', untagged=untagged,
                         variants=[_variant(p, serde.get('rename_all'), untagged, line) for p in _split(body)])
        types[name] = model
    return types, dict(IMPL_KIND.findall(masked))


def read(directory: str) -> tuple[dict, dict]:
    """parse_source over every .rs file under `directory`. A type name defined twice is refused, since the contract
    knows types by name alone."""
    types, objects = {}, {}
    for root, directories, files in sorted(os.walk(directory)):
        directories.sort()
        for file in sorted(files):
            if file.endswith('.rs'):
                path = os.path.join(root, file)
                with open(path, encoding='utf-8') as handle:
                    found, kinds = parse_source(handle.read(), os.path.relpath(path, directory))
                for name, model in found.items():
                    if name in types:
                        raise Unsupported(f'{name} is defined twice: {types[name]["source"]} and {model["source"]}')
                    types[name] = model
                objects.update(kinds)
    return types, objects


def named(kind: str) -> list[str]:
    """The type names a type expression mentions."""
    return re.findall(r'[A-Za-z_]\w*', kind)


def _mentions(model: dict) -> list[str]:
    """The type names a parsed type refers to, which merged follows into the later sources."""
    if model['kind'] == 'newtype':
        return named(model['type'])
    if model['kind'] == 'struct':
        return [name for field in model['fields'] for name in named(field['type'])]
    return [name for variant in model['variants'] for name in
            named(variant.get('type', '')) + [n for f in variant.get('fields', []) for n in named(f['type'])]]


def merged(server: str, sources: list[tuple[str, str, dict, dict]], roots: tuple[str, ...] = ()) -> dict:
    """One contract: every type the first source defines, the `roots` named from the later ones (the types the server
    reads outside its ActivityPub crate: WebFinger, NodeInfo), and what they all reach in the later ones."""
    own_types, objects = sources[0][2], dict(sources[0][3])
    types, queue = dict(own_types), list(own_types)
    for root in roots:
        found = [other[root] for _name, _version, other, _objects in sources[1:] if root in other]
        if not found:
            raise Unsupported(f'root {root} is in no source')
        types[root] = found[0]
        queue.append(root)
    while queue:
        for name in _mentions(types[queue.pop()]):
            if name in types:
                continue
            for _source_name, _version, other, _objects in sources[1:]:
                if name in other:
                    types[name] = other[name]
                    queue.append(name)
                    break
    for name in list(types):
        types[name] = dict(types[name], source=_labelled(sources, name, types[name]['source']))
    return {'server': server, 'sources': {name: version for name, version, _types, _objects in sources},
            'objects': objects, 'types': dict(sorted(types.items()))}


def _labelled(sources: list, name: str, where: str) -> str:
    """A type's source line with the name and version of the source it came from."""
    for source_name, version, types, _objects in sources:
        if name in types and types[name]['source'] == where:
            return f'{source_name} {version} {where}'
    raise Unsupported(f'{name}: no source')   # pragma: no cover - every type came from a source


if __name__ == '__main__':  # pragma: no cover - a command line
    read_sources, extra = [], ()
    for argument in sys.argv[2:]:
        if argument.startswith('roots='):
            extra = tuple(argument[len('roots='):].split(','))
            continue
        source_name, version, directory = argument.split('=', 2)
        read_sources.append((source_name, version, *read(directory)))
    json.dump(merged(sys.argv[1], read_sources, extra), sys.stdout, indent=1, sort_keys=False)
    sys.stdout.write('\n')
