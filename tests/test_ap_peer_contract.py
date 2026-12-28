"""The peer contracts: the reader of a Rust server's serde types (interop/rust_models.py) and the checker that applies
serde's rules to a document (tests/ap_peer_contract.py).

The checker is proved against Lemmy's own verdicts: it accepts every sample document Lemmy's tests parse as a type,
and refuses the one they require to fail.
"""
import json
from pathlib import Path

import pytest

from interop import rust_models
from tests import ap_peer_contract
from tests.ap_peer_contract import Incomplete, check, contract, split

DOCUMENTS = Path(__file__).parent / 'fixtures' / 'ap_documents'
LEMMY_TYPES = json.loads((DOCUMENTS / 'lemmy-0.19.22.types.json').read_text())


def _document(name):
    return json.loads((DOCUMENTS / 'lemmy-0.19.22' / name).read_text())


@pytest.mark.parametrize('name, kind', [(name, kind) for name, kinds in LEMMY_TYPES['parses'].items()
                                        for kind in kinds])
def test_every_document_lemmys_tests_parse_is_accepted(name, kind):
    assert check(_document(name), kind, contract('lemmy')) == ([], [])


@pytest.mark.parametrize('name, kind', [(name, kind) for name, kinds in LEMMY_TYPES['refused'].items()
                                        for kind in kinds])
def test_the_document_lemmys_tests_refuse_is_refused(name, kind):
    refusals, _losses = check(_document(name), kind, contract('lemmy'))
    assert refusals == ['$.inReplyTo: must not be present']


def test_every_vendored_document_is_typed():
    on_disk = {str(path.relative_to(DOCUMENTS / 'lemmy-0.19.22')) for path in (DOCUMENTS / 'lemmy-0.19.22').rglob('*.json')}
    assert on_disk == set(LEMMY_TYPES['parses']) | set(LEMMY_TYPES['refused'])


def test_the_lemmy_contract_records_what_it_was_read_from():
    lemmy = contract('lemmy')
    assert lemmy['sources'] == {'lemmy': '0.19.22', 'lemmy_routes': '0.19.22', 'activitypub_federation': '0.5.12',
                               'activitystreams-kinds': '0.3.0'}
    assert lemmy['objects']['ApubPerson'] == 'Person'
    person = {field['key']: field for field in lemmy['types']['Person']['fields']}
    assert person['outbox']['required'], 'the rule INC-2026-011 broke'
    assert lemmy['types']['Person']['source'].startswith('lemmy 0.19.22 protocol/objects/person.rs:')


MODEL = {'server': 'toy', 'types': {
    'Actor': {'kind': 'struct', 'fields': [
        {'key': 'type', 'aliases': [], 'type': 'ActorType', 'required': True, 'with': None, 'flatten': False},
        {'key': 'id', 'aliases': [], 'type': 'ObjectId<ApubPerson>', 'required': True, 'with': None, 'flatten': False},
        {'key': 'name', 'aliases': ['displayName'], 'type': 'Option<String>', 'required': False, 'with': None,
         'flatten': False},
        {'key': 'to', 'aliases': [], 'type': 'Vec<Url>', 'required': False, 'with': 'one_or_many', 'flatten': False},
        {'key': 'cc', 'aliases': [], 'type': 'Option<Vec<Url>>', 'required': False, 'with': 'one_or_many',
         'flatten': False},
        {'key': 'owner', 'aliases': [], 'type': '[Url;1]', 'required': False, 'with': 'one', 'flatten': False},
        {'key': 'icon', 'aliases': [], 'type': 'Option<Image>', 'required': False, 'with': 'skip_error',
         'flatten': False},
        {'key': 'inReplyTo', 'aliases': [], 'type': 'Option<String>', 'required': False, 'with': 'not_present',
         'flatten': False},
        {'key': 'other', 'aliases': [], 'type': 'Map<String,Value>', 'required': False, 'with': None,
         'flatten': True},
        {'key': 'object', 'aliases': [], 'type': 'Option<IdOrNested<Image>>', 'required': False, 'with': None,
         'flatten': False},
    ]},
    'ActorType': {'kind': 'enum', 'untagged': False, 'variants': [{'name': 'Person', 'value': 'Person'}]},
    'Image': {'kind': 'struct', 'fields': [
        {'key': 'url', 'aliases': [], 'type': 'Url', 'required': True, 'with': None, 'flatten': False}]},
    'IdOrNested': {'kind': 'enum', 'untagged': True, 'parameters': ['Kind'], 'variants': [
        {'name': 'Id', 'type': 'Url'}, {'name': 'Nested', 'type': 'Kind'}]},
    'Wrapped': {'kind': 'newtype', 'type': 'Box<Image>'},
    'Inline': {'kind': 'enum', 'untagged': True, 'variants': [
        {'name': 'Public', 'value': 'public'}, {'name': 'Shape', 'fields': [
            {'key': 'size', 'aliases': [], 'type': 'u8', 'required': True, 'with': None, 'flatten': False}]}]},
}}
ACTOR = {'type': 'Person', 'id': 'https://a.example/u/x'}


def test_a_minimal_valid_actor_passes():
    assert check(ACTOR, 'Actor', MODEL) == ([], [])


def test_a_missing_required_field_and_a_wrong_type_are_refused():
    assert check({'type': 'Group'}, 'Actor', MODEL)[0] == [
        '$.type: "Group" is not one of [\'Person\'] (ActorType)', '$.id: missing']


@pytest.mark.parametrize('value, problem', [
    (None, 'not a URL string'), ('/u/x', 'not an absolute URL'), ('https:///x', 'not an absolute URL'),
    ('acct:x@a.example', None), ('HTTPS://A.EXAMPLE', None)])
def test_a_url_is_what_rusts_url_crate_takes(value, problem):
    refusals, _ = check(dict(ACTOR, id=value), 'Actor', MODEL)
    assert (refusals[0].split(': ')[1].startswith(problem) if problem else refusals == [])


def test_an_option_takes_null_or_the_value_under_an_alias():
    assert check(dict(ACTOR, name=None), 'Actor', MODEL) == ([], [])
    assert check(dict(ACTOR, displayName=5), 'Actor', MODEL)[0] == ['$.name: not a string: 5']


@pytest.mark.parametrize('to, refused', [('https://b.example', False), (['https://b.example'], False), ([], False),
                                         ('nope', True), (5, True)])
def test_one_or_many_takes_a_value_or_an_array(to, refused):
    assert bool(check(dict(ACTOR, to=to, cc=to), 'Actor', MODEL)[0]) is refused


def test_one_or_many_on_an_option_takes_null():
    assert check(dict(ACTOR, cc=None), 'Actor', MODEL) == ([], [])


@pytest.mark.parametrize('owner, refused', [('https://b.example', False), (['https://b.example'], False),
                                            (['https://b.example', 'https://c.example'], True), ([], True)])
def test_one_takes_a_value_or_an_array_of_exactly_one(owner, refused):
    assert bool(check(dict(ACTOR, owner=owner), 'Actor', MODEL)[0]) is refused


def test_a_skip_error_field_is_a_loss_not_a_refusal():
    assert check(dict(ACTOR, icon={'url': 'relative'}), 'Actor', MODEL) == (
        [], ["$.icon.url: not an absolute URL: 'relative'"])


def test_not_present_refuses_any_value_but_null():
    assert check(dict(ACTOR, inReplyTo=None), 'Actor', MODEL) == ([], [])
    assert check(dict(ACTOR, inReplyTo='https://b.example'), 'Actor', MODEL)[0] == ['$.inReplyTo: must not be present']


def test_a_flattened_field_and_unknown_fields_are_ignored():
    assert check(dict(ACTOR, other=1, anything={'x': 1}), 'Actor', MODEL) == ([], [])


def test_a_flattened_field_of_named_keys_is_an_incomplete_contract_not_a_pass():
    flat = {'key': 'rest', 'aliases': [], 'type': 'Image', 'required': False, 'with': None, 'flatten': True}
    model = dict(MODEL, types=dict(MODEL['types'], Flat={'kind': 'struct', 'fields': [flat]}))
    with pytest.raises(ap_peer_contract.Incomplete, match='Flat.rest flattens a Image'):
        check({'url': 5}, 'Flat', model)


def test_an_untagged_generic_enum_tries_each_variant_and_names_the_closest():
    assert check(dict(ACTOR, object='https://b.example/i'), 'Actor', MODEL) == ([], [])
    assert check(dict(ACTOR, object={'url': 'https://b.example/i.png'}), 'Actor', MODEL) == ([], [])
    refusals, _ = check(dict(ACTOR, object={'url': 5}), 'Actor', MODEL)
    assert refusals == ['$.object: matches no variant of IdOrNested; closest, Id: $.object: not a URL string: '
                        '{"url": 5}']


def test_an_untagged_enum_takes_a_unit_value_or_a_struct_variant():
    assert check('public', 'Inline', MODEL) == ([], [])
    assert check({'size': 3}, 'Inline', MODEL) == ([], [])
    assert check({'size': 300}, 'Inline', MODEL)[0][0].startswith('$: matches no variant of Inline')


def test_a_newtype_and_a_box_are_their_inner_type():
    assert check({'url': 'https://b.example'}, 'Wrapped', MODEL) == ([], [])
    assert check([1], 'Wrapped', MODEL)[0] == ['$: not an object (a Image): [1]']


@pytest.mark.parametrize('value, kind, refused', [
    ('2025-01-02T03:04:05Z', 'DateTime<Utc>', False), ('2025-01-02T03:04:05.123+00:00', 'DateTime<Utc>', False),
    ('2025-01-02T03:04:05', 'DateTime<Utc>', True), (5, 'DateTime<Utc>', True),
    (True, 'bool', False), (1, 'bool', True), (5, 'i32', False), (True, 'i32', True), (2 ** 31, 'i32', True),
    (-1, 'u32', True), (1.5, 'f64', False), (True, 'f64', True), ({'a': 1}, 'Value', False),
    ({'a': 1}, 'Map<String,Value>', False), ([], 'Map<String,Value>', True), (None, '()', False), (0, '()', True),
    (['a'], 'Vec<String>', False), ('a', 'Vec<String>', True), (['a'], '[String;1]', False),
    (['a', 'b'], '[String;1]', True), ('x', 'String', False), (1, 'String', True), (None, 'Option<u8>', False)])
def test_the_primitives(value, kind, refused):
    assert bool(check(value, kind, MODEL)[0]) is refused


def test_an_undefined_type_is_an_incomplete_contract_not_a_pass():
    with pytest.raises(Incomplete):
        check({}, 'Nowhere', MODEL)


def test_split_reads_generics_and_arrays():
    assert split('Option<Vec<Url>>') == ('Option', ['Vec<Url>'])
    assert split('Map<String,Value>') == ('Map', ['String', 'Value'])
    assert split('[ObjectId<A>;1]') == ('Array1', ['ObjectId<A>'])
    assert split('Url') == ('Url', [])


def test_contracts_are_read_once():
    assert ap_peer_contract.contract('lemmy') is ap_peer_contract.contract('lemmy')


SOURCE = r'''
use serde::Deserialize;
/// A doc comment with "quotes" and a { brace
#[derive(Clone, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Person {
  #[serde(rename = "type")]
  pub(crate) kind: PersonType,
  pub(crate) id: ObjectId<ApubPerson>,  // https://not-a-comment-end.example/{
  pub(crate) preferred_username: String,
  #[serde(deserialize_with = "deserialize_one_or_many", default)]
  pub(crate) to: Vec<Url>,
  #[serde(deserialize_with = "deserialize_skip_error")]
  pub(crate) icon: Option<Image>,
  #[serde(alias = "displayName", alias = "nick")]
  pub(crate) name: Option<String>,
  #[serde(flatten)]
  pub(crate) other: Map<String, Value>,
  #[serde(skip)]
  pub(crate) cached: Option<String>,
  pub r#ref: Option<Url>,
}

#[derive(Deserialize)]
#[serde(untagged)]
pub enum IdOrNested<Kind: Clone> {
  Id(Url),
  Nested(Box<Kind>),
  Shape { size: u8 },
}

#[derive(Deserialize)]
pub enum Media {
  #[serde(rename = "text/html")]
  Html,
}

#[derive(Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Level { High, LowLevel }

#[derive(Deserialize)]
#[serde(transparent)]
pub struct Id { inner: Url }

#[derive(Deserialize)]
pub struct Wrapper(pub Box<Url>, PhantomData<Kind>);

pub struct NotSerde { a: String }

kind!(PersonType, Person);

impl Object for ApubPerson {
  type DataType = Ctx;
  type Kind = Person;
}

const S: &str = r#"pub struct Fake { a: b }"#;
const C: char = '{';

#[cfg(test)]
mod tests {
  #[derive(Deserialize)]
  pub struct OnlyInTests { a: String }
}
'''


def test_the_reader_keeps_what_serde_derives_read():
    types, objects = rust_models.parse_source(SOURCE, 'person.rs')
    assert objects == {'ApubPerson': 'Person'}
    assert set(types) == {'Person', 'IdOrNested', 'Media', 'Level', 'Id', 'Wrapper', 'PersonType'}
    fields = {field['key']: field for field in types['Person']['fields']}
    assert list(fields) == ['type', 'id', 'preferredUsername', 'to', 'icon', 'name', 'other', 'ref']
    assert fields['type'] == {'key': 'type', 'aliases': [], 'type': 'PersonType', 'required': True, 'with': None,
                              'flatten': False}
    assert fields['to']['with'] == 'one_or_many' and not fields['to']['required']
    assert fields['icon']['required'], 'an Option read by deserialize_with, without default, must be present'
    assert fields['name']['aliases'] == ['displayName', 'nick'] and not fields['name']['required']
    assert fields['other']['flatten'] and not fields['other']['required']
    assert types['Person']['source'] == 'person.rs:6' and types['Person']['deny_unknown'] is False
    assert types['IdOrNested'] == {'source': 'person.rs:26', 'parameters': ['Kind'], 'kind': 'enum', 'untagged': True,
                                   'variants': [{'name': 'Id', 'type': 'Url'}, {'name': 'Nested', 'type': 'Box<Kind>'},
                                                {'name': 'Shape', 'fields': [{
                                                    'key': 'size', 'aliases': [], 'type': 'u8', 'required': True,
                                                    'with': None, 'flatten': False}]}]}
    assert types['Media']['variants'] == [{'name': 'Html', 'value': 'text/html'}]
    assert [v['value'] for v in types['Level']['variants']] == ['high', 'lowlevel']
    assert types['Id']['type'] == 'Url' and types['Wrapper']['type'] == 'Box<Url>'
    assert types['PersonType']['variants'] == [{'name': 'Person', 'value': 'Person'}]


@pytest.mark.parametrize('source, message', [
    ('#[derive(Deserialize)]\npub struct A { #[serde(deserialize_with = "mine")] a: String }', 'deserialize_with'),
    ('#[derive(Deserialize)]\npub enum A { B(String) }', 'externally tagged'),
    ('#[derive(Deserialize)]\n#[serde(untagged)]\npub enum A { B(String, u8) }', 'tuple variant'),
    ('#[derive(Deserialize)]\npub struct A(String, u8);', 'not a newtype'),
    ('#[derive(Deserialize)]\n#[serde(rename_all = "SCREAMING_SNAKE_CASE")]\npub struct A { a: u8 }', 'rename_all'),
    ('#[derive(Deserialize)]\npub struct A { a u8 }', 'field'),
    ('#[derive(Deserialize)]\n#[serde(untagged)]\npub enum A { B = 1 }', 'variant'),
    ('#[derive(Deserialize)]\npub struct A { a: u8 ', 'unbalanced'),
])
def test_the_reader_stops_on_what_it_cannot_express(source, message):
    with pytest.raises(rust_models.Unsupported, match=message):
        rust_models.parse_source(source, 'a.rs')


def test_snake_case_variants():
    types, _ = rust_models.parse_source(
        '#[derive(Deserialize)]\n#[serde(rename_all = "snake_case")]\npub enum A { LowLevel }', 'a.rs')
    assert types['A']['variants'] == [{'name': 'LowLevel', 'value': 'low_level'}]


def _tree(tmp_path, files):
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    return str(tmp_path)


def test_a_server_is_merged_with_the_library_types_it_reaches(tmp_path):
    own = rust_models.read(_tree(tmp_path / 'own', {
        'a.rs': '#[derive(Deserialize)]\npub struct A { k: Key, u: Url }',
        'notes.txt': 'not rust',
        'sub/b.rs': 'impl Collection for Outbox { type Kind = OutboxDoc; }'}))
    library = rust_models.read(_tree(tmp_path / 'lib', {
        'k.rs': '#[derive(Deserialize)]\npub struct Key { id: String, nested: Inner }\n'
                '#[derive(Deserialize)]\npub struct Inner { x: u8 }\n'
                '#[derive(Deserialize)]\npub struct Unused { x: u8 }'}))

    merged = rust_models.merged('toy', [('toy', '1.0', *own), ('lib', '2.0', *library)])

    assert merged['sources'] == {'toy': '1.0', 'lib': '2.0'}
    assert merged['objects'] == {'Outbox': 'OutboxDoc'}
    assert list(merged['types']) == ['A', 'Inner', 'Key']
    assert merged['types']['Key']['source'] == 'lib 2.0 k.rs:2'
    assert merged['types']['A']['source'] == 'toy 1.0 a.rs:2'


def test_a_type_defined_twice_stops_the_read(tmp_path):
    with pytest.raises(rust_models.Unsupported, match='defined twice'):
        rust_models.read(_tree(tmp_path, {'a.rs': '#[derive(Deserialize)]\npub struct A { x: u8 }',
                                          'b.rs': '#[derive(Deserialize)]\npub struct A { y: u8 }'}))


def test_named_lists_the_type_names_an_expression_mentions():
    assert rust_models.named('Option<Vec<ObjectId<ApubPerson>>>') == ['Option', 'Vec', 'ObjectId', 'ApubPerson']


def test_a_struct_wide_default_makes_every_field_optional():
    types, _ = rust_models.parse_source(
        '#[derive(Deserialize)]\n#[serde(rename_all = "camelCase", default)]\npub struct N { open_registrations: bool }',
        'n.rs')
    assert types['N']['fields'][0]['key'] == 'openRegistrations' and not types['N']['fields'][0]['required']


def test_roots_bring_in_types_the_server_reads_outside_its_own_source(tmp_path):
    own = rust_models.read(_tree(tmp_path / 'own', {'a.rs': '#[derive(Deserialize)]\npub struct A { x: u8 }'}))
    library = rust_models.read(_tree(tmp_path / 'lib', {
        'w.rs': '#[derive(Deserialize)]\npub struct Webfinger { links: Vec<Link> }\n'
                '#[derive(Deserialize)]\npub struct Link { href: Option<Url> }'}))
    merged = rust_models.merged('toy', [('toy', '1', *own), ('lib', '2', *library)], ('Webfinger',))
    assert list(merged['types']) == ['A', 'Link', 'Webfinger']
    with pytest.raises(rust_models.Unsupported, match='root Nowhere is in no source'):
        rust_models.merged('toy', [('toy', '1', *own), ('lib', '2', *library)], ('Nowhere',))


@pytest.mark.parametrize('value, kind, refusals', [
    ({'a': 'x'}, 'HashMap<String,String>', []),
    ({'a': ['x']}, 'HashMap<String,String>', ['$.a: not a string: ["x"]']),
    ({'https://a.example/p': 'x'}, 'HashMap<Url,String>', []),
    ({'p': 'x'}, 'HashMap<Url,String>', ["$: key 'p': not an absolute URL: 'p'"]),
    ({'a': {'deep': 1}}, 'Map<String,Value>', []),
    ([], 'HashMap<String,String>', ['$: not an object: []'])])
def test_a_maps_keys_and_values_are_checked(value, kind, refusals):
    assert check(value, kind, MODEL)[0] == refusals


def test_a_fetched_reference_must_lead_to_the_document_the_peer_expects():
    model = {'server': 'toy', 'objects': {'ApubPerson': 'Person', 'Either': 'PersonOrGroup'}, 'types': {
        'Like': {'kind': 'struct', 'fields': [
            {'key': 'actor', 'aliases': [], 'type': 'ObjectId<ApubPerson>', 'required': True, 'with': None,
             'flatten': False},
            {'key': 'object', 'aliases': [], 'type': 'ObjectId<Either>', 'required': True, 'with': None,
             'flatten': False},
            {'key': 'to', 'aliases': [], 'type': 'ObjectId<ApubPerson>', 'required': True, 'with': None,
             'flatten': False}]},
        'PersonOrGroup': {'kind': 'enum', 'untagged': True, 'variants': [
            {'name': 'Person', 'type': 'Box<Person>'}, {'name': 'Group', 'type': 'Group'}]}}}
    kinds = {'https://a.example/u/x': 'Person', 'https://a.example/c/y': 'Group'}

    def resolve(url, path):
        return None if path.endswith('.to') else kinds.get(url)

    like = {'actor': 'https://a.example/u/x', 'object': 'https://a.example/c/y', 'to': 'https://a.example/c/y'}
    assert check(like, 'Like', model, resolve=resolve) == ([], [])
    assert check(dict(like, actor='https://a.example/c/y'), 'Like', model, resolve=resolve)[0] == [
        '$.actor: https://a.example/c/y is a Group, not a Person (ApubPerson)']
    assert check(dict(like, actor='https://unknown.example/u'), 'Like', model, resolve=resolve) == ([], [])
    assert check(dict(like, actor='https://a.example/c/y'), 'Like', model) == ([], []), 'no resolver, no fetch'
