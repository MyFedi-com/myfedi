"""The NodeInfo documents validate against the NodeInfo 2.0 and 2.1 JSON schemas.

The schemas are embedded below, their rules exactly as published in the NodeInfo repository (schemas/2.0/schema.json and
schemas/2.1/schema.json, JSON Schema draft-04) with only the `description` texts left out, and checked by a validator of
the keywords they use; nothing is fetched.
"""
import re

import pytest
from flask import g

from app import cache, db
from app.client_identity import PIXELFED_NODEINFO
from app.models import Site

PROTOCOLS = ['activitypub', 'buddycloud', 'dfrn', 'diaspora', 'libertree', 'ostatus', 'pumpio', 'tent', 'xmpp', 'zot']
INBOUND = ['atom1.0', 'gnusocial', 'imap', 'pnut', 'pop3', 'pumpio', 'rss2.0', 'twitter']
OUTBOUND = ['atom1.0', 'blogger', 'buddycloud', 'diaspora', 'dreamwidth', 'drupal', 'facebook', 'friendica',
            'gnusocial', 'google', 'insanejournal', 'libertree', 'linkedin', 'livejournal', 'mediagoblin', 'myspace',
            'pinterest', 'pnut', 'posterous', 'pumpio', 'redmatrix', 'rss2.0', 'smtp', 'tent', 'tumblr', 'twitter',
            'wordpress', 'xmpp']
COUNT = {'type': 'integer', 'minimum': 0}


def nodeinfo_schema(version: str, software_extra: dict) -> dict:
    """The published schema of this version; `software_extra` holds the properties `software` may have besides its name
    and version.
    """
    return {
        'type': 'object', 'additionalProperties': False,
        'required': ['version', 'software', 'protocols', 'services', 'openRegistrations', 'usage', 'metadata'],
        'properties': {
            'version': {'enum': [version]},
            'software': {'type': 'object', 'additionalProperties': False, 'required': ['name', 'version'],
                         'properties': {'name': {'type': 'string', 'pattern': '^[a-z0-9-]+$'},
                                        'version': {'type': 'string'}, **software_extra}},
            'protocols': {'type': 'array', 'minItems': 1, 'items': {'enum': PROTOCOLS}},
            'services': {'type': 'object', 'additionalProperties': False, 'required': ['inbound', 'outbound'],
                         'properties': {'inbound': {'type': 'array', 'minItems': 0, 'items': {'enum': INBOUND}},
                                        'outbound': {'type': 'array', 'minItems': 0, 'items': {'enum': OUTBOUND}}}},
            'openRegistrations': {'type': 'boolean'},
            'usage': {'type': 'object', 'additionalProperties': False, 'required': ['users'],
                      'properties': {'users': {'type': 'object', 'additionalProperties': False,
                                               'properties': {'total': COUNT, 'activeHalfyear': COUNT,
                                                              'activeMonth': COUNT}},
                                     'localPosts': COUNT, 'localComments': COUNT}},
            'metadata': {'type': 'object', 'minProperties': 0, 'additionalProperties': True},
        },
    }


SCHEMAS = {'2.0': nodeinfo_schema('2.0', {}),
           '2.1': nodeinfo_schema('2.1', {'repository': {'type': 'string'}, 'homepage': {'type': 'string'}})}

TYPES = {'object': dict, 'array': list, 'string': str, 'boolean': bool}


def violations(document, schema, path='$') -> list[str]:
    """Every way `document` breaks `schema`, for the draft-04 keywords the NodeInfo schemas use."""
    found = []
    kind = schema.get('type')
    if kind == 'integer':
        if not isinstance(document, int) or isinstance(document, bool):
            return [f'{path}: not an integer']
    elif kind is not None and (not isinstance(document, TYPES[kind]) or (kind != 'boolean' and
                                                                          isinstance(document, bool))):
        return [f'{path}: not a {kind}']
    if 'enum' in schema and document not in schema['enum']:
        found.append(f'{path}: {document!r} is not one of {schema["enum"]}')
    if 'pattern' in schema and not re.search(schema['pattern'], document):
        found.append(f'{path}: {document!r} does not match {schema["pattern"]}')
    if 'minimum' in schema and document < schema['minimum']:
        found.append(f'{path}: below {schema["minimum"]}')
    if 'minItems' in schema and len(document) < schema['minItems']:
        found.append(f'{path}: fewer than {schema["minItems"]} items')
    if 'minProperties' in schema and len(document) < schema['minProperties']:
        found.append(f'{path}: fewer than {schema["minProperties"]} properties')
    for item_index, item in enumerate(document if kind == 'array' else ()):
        found.extend(violations(item, schema.get('items', {}), f'{path}[{item_index}]'))
    if kind == 'object':
        properties = schema.get('properties', {})
        found.extend(f'{path}: {name} is required' for name in schema.get('required', []) if name not in document)
        for name, value in document.items():
            if name in properties:
                found.extend(violations(value, properties[name], f'{path}.{name}'))
            elif schema.get('additionalProperties') is False:
                found.append(f'{path}: {name} is not allowed')
    return found


@pytest.fixture
def served(app, api_baseline):
    """A function that GETs a path afresh, optionally as this user agent."""
    g.site = db.session.get(Site, 1)
    cache.clear()

    def get(path, user_agent=None):
        cache.clear()
        headers = {'User-Agent': user_agent} if user_agent else {}
        return app.test_client().get(path, headers=headers)
    return get


@pytest.mark.parametrize('path, version', [('/nodeinfo/2.0', '2.0'), ('/nodeinfo/2.0.json', '2.0'),
                                           (PIXELFED_NODEINFO, '2.0'),
                                           ('/nodeinfo/2.1', '2.1'), ('/nodeinfo/2.1.json', '2.1')])
@pytest.mark.parametrize('user_agent', [None, 'Jerboa/0.0.80', 'PixelDroid/1.0'],
                         ids=['any agent', 'Jerboa', 'PixelDroid'])
def test_each_nodeinfo_document_is_valid_against_its_schema(served, path, version, user_agent):
    """Every path, and every agent that is told another software's name, gets a document its schema accepts, with the
    media type naming that schema (the NodeInfo protocol's `profile` parameter).
    """
    response = served(path, user_agent)

    assert response.status_code == 200
    document = response.get_json()
    assert document['version'] == version
    assert violations(document, SCHEMAS[version]) == []
    assert response.headers['Content-Type'] == \
        f'application/json; profile="http://nodeinfo.diaspora.software/ns/schema/{version}#"'


def test_the_two_point_oh_document_says_it_connects_to_no_third_party_services(served):
    assert served('/nodeinfo/2.0').get_json()['services'] == {'inbound': [], 'outbound': []}
    assert served('/nodeinfo/2.0').get_json()['metadata'] == {}


# The validator itself: a valid document, and a sample of each rule broken.
VALID_20 = {'version': '2.0', 'software': {'name': 'piefed', 'version': '1.0'}, 'protocols': ['activitypub'],
            'services': {'inbound': [], 'outbound': []}, 'openRegistrations': False,
            'usage': {'users': {'total': 1, 'activeHalfyear': 1, 'activeMonth': 1}, 'localPosts': 0,
                      'localComments': 0}, 'metadata': {}}


def test_the_validator_accepts_a_valid_document():
    assert violations(VALID_20, SCHEMAS['2.0']) == []


def test_the_document_the_two_point_oh_route_served_before_is_invalid():
    before = {name: value for name, value in VALID_20.items() if name not in ('services', 'metadata')}
    assert violations(before, SCHEMAS['2.0']) == ['$: services is required', '$: metadata is required']


@pytest.mark.parametrize('change, expected', [
    (('version', '2.1'), "$.version: '2.1' is not one of ['2.0']"),
    (('software', {'name': 'PieFed', 'version': '1'}), "$.software.name: 'PieFed' does not match ^[a-z0-9-]+$"),
    (('software', {'name': 'piefed', 'version': '1', 'homepage': 'x'}), '$.software: homepage is not allowed'),
    (('protocols', []), '$.protocols: fewer than 1 items'),
    (('protocols', ['smtp']), "$.protocols[0]: 'smtp' is not one of " + str(PROTOCOLS)),
    (('services', {'inbound': []}), '$.services: outbound is required'),
    (('openRegistrations', 'no'), '$.openRegistrations: not a boolean'),
    (('usage', {'users': {'total': -1}}), '$.usage.users.total: below 0'),
    (('usage', {'users': {'total': True}}), '$.usage.users.total: not an integer'),
    (('usage', {}), '$.usage: users is required'),
    (('metadata', []), '$.metadata: not a object'),
    (('extra', 1), '$: extra is not allowed'),
    (('protocols', 'activitypub'), '$.protocols: not a array'),
    (('openRegistrations', 0), '$.openRegistrations: not a boolean'),
])
def test_the_validator_catches_each_rule(change, expected):
    name, value = change
    assert violations({**VALID_20, name: value}, SCHEMAS['2.0']) == [expected]


def test_minimum_properties_is_checked():
    assert violations({}, {'type': 'object', 'minProperties': 1}) == ['$: fewer than 1 properties']


def test_a_true_is_not_an_object_string_or_array():
    assert violations(True, {'type': 'string'}) == ['$: not a string']
