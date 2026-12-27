"""The types of lemmy-js-client 1.0 that the /api/v4 tests check answers against. Covers the generator that reads them
from ts-rs's `.d.ts` files (interop/apps/ts_models.py) and the checker (tests/lemmy_v4_contract.py). The checker is
strict: a field without `?` must be there, none may be null, and none may be undeclared.
"""
import json
from pathlib import Path

import pytest

from interop.apps import ts_models
from tests import lemmy_v4_contract as contract

TYPES = {
    'Post.d.ts': '''import type { PostId } from "./PostId";
/**
 * A post.
 */
export type Post = {
    id: PostId;
    /**
     * An optional link.
     */
    url?: string;
    tags: Array<string>;
    metadata?: { [key in string]?: string; };
};''',
    'PostId.d.ts': 'export type PostId = number;',
    'Sort.d.ts': '// a comment line\nexport type Sort = "hot" | "new";',
    'Paged.d.ts': 'export type Paged<T> = { items: Array<T>; next_page?: string; };',
    'Either.d.ts': 'export type Either = ({ type_: "post"; } & Post) | ({ type_: "sort"; } & Sorted);',
    'Sorted.d.ts': 'export type Sorted = { sort: Sort; };',
    'LemmyErrorType.d.ts': 'export type LemmyErrorType = { error: "a"; } | { error: "b"; message: string; };',
    'Unreached.d.ts': 'export type Unreached = { id: number; };',
    'README.md': 'not a type',
}


@pytest.fixture
def types(tmp_path):
    """The types the generator reads from TYPES, starting from Paged, Either and LemmyErrorType."""
    for name, source in TYPES.items():
        (tmp_path / name).write_text(source)
    return ts_models.reached(ts_models.read(str(tmp_path)), ['Paged', 'Either', 'LemmyErrorType'])


def test_each_shape_ts_rs_writes_is_read(types):
    assert types['Post'] == {'kind': 'object', 'fields': [
        {'key': 'id', 'type': 'PostId', 'optional': False}, {'key': 'url', 'type': 'string', 'optional': True},
        {'key': 'tags', 'type': 'Array<string>', 'optional': False},
        {'key': 'metadata', 'type': 'Map', 'optional': True}]}
    assert types['PostId'] == {'kind': 'alias', 'type': 'number'}
    assert types['Sort'] == {'kind': 'enum', 'values': ['hot', 'new']}
    assert types['Paged']['params'] == ['T'] and types['Paged']['fields'][0]['type'] == 'Array<T>'
    assert types['Either'] == {'kind': 'tagged', 'tag': 'type_', 'variants': {'post': 'Post', 'sort': 'Sorted'}}
    assert types['LemmyErrorType'] == {'kind': 'enum', 'values': ['a', 'b']}
    assert 'Unreached' not in types and 'Sorted' in types


def test_the_fixture_is_the_library_the_spec_names():
    models = json.loads((Path(__file__).parent / 'fixtures' / 'lemmy_v4_models.json').read_text())
    assert models['library'] == 'lemmy-js-client 1.0.0-low-bandwidth-mode.2'
    assert 'PostView' in models['types'] and 'not_found' in models['types']['LemmyErrorType']['values']


def _person(**changes):
    """A valid Person with `changes`; the value 'gone' leaves a field out."""
    person = {'id': 1, 'name': 'a', 'published_at': '2026-01-02T03:04:05.123456Z', 'ap_id': 'x', 'local': True,
              'last_refreshed_at': '2026-01-02T03:04:05Z',
              'deleted': False, 'bot_account': False, 'instance_id': 1, 'post_count': 0, 'comment_count': 0}
    person.update(changes)
    return {key: value for key, value in person.items() if value != 'gone'}


def test_the_checker_is_strict_both_ways():
    assert contract.problems(_person(), 'Person') == []
    assert contract.problems(_person(display_name='A'), 'Person') == []
    assert contract.problems(_person(display_name=None), 'Person') == ['.display_name: null']
    assert contract.problems(_person(name='gone'), 'Person') == ['.name: missing']
    assert contract.problems(_person(published='x'), 'Person') == ['.published: not declared']
    assert contract.problems(_person(id='1', local=1), 'Person') == [".id: '1', not number", '.local: 1, not boolean']


@pytest.mark.parametrize('moment', ['2026-01-02T03:04:05Z', '2026-01-02T03:04:05.123456Z', '2026-01-02T03:04:05.1Z',
                                    '2026-01-02T03:04:05+00:00', '2026-01-02T03:04:05.000-05:30',
                                    '2026-01-02t03:04:05z', '2016-12-31T23:59:60Z'])
def test_a_time_is_an_rfc_3339_date_time(moment):
    assert contract.problems(_person(published_at=moment), 'Person') == []


@pytest.mark.parametrize('moment', ['x', '', '2026-01-02T03:04:05.123456+00:00Z', '2026-01-02T03:04:05',
                                    '2026-01-02 03:04:05Z', '2026-01-02', '2026-02-30T03:04:05Z',
                                    '2026-01-02T24:00:00Z', '26-01-02T03:04:05Z',
                                    '2026-01-02T03:04:05+0000', '2026-01-02T03:61:05Z'],
                         ids=['word', 'empty', 'offset-and-z', 'no-zone', 'space', 'date-only', 'feb-30', 'hour-24',
                              'two-digit-year', 'offset-without-colon', 'minute-61'])
def test_a_time_that_is_not_rfc_3339_is_a_problem(moment):
    """The library types a time only as a string, so the checker must check its form itself."""
    assert contract.problems(_person(last_refreshed_at=moment), 'Person') == \
        [f'.last_refreshed_at: {moment!r}, not an RFC 3339 date-time']


def test_a_time_of_the_wrong_type_is_named_once():
    assert contract.problems(_person(published_at=3), 'Person') == ['.published_at: 3, not string']


def test_the_checker_reads_generics_unions_enums_and_lists():
    assert contract.problems({'items': [_person()]}, 'PagedResponse<Person>') == []
    assert contract.problems({'items': [{}]}, 'PagedResponse<Person>')[0] == '.items[0].id: missing'
    assert contract.problems({'items': 'x'}, 'PagedResponse<Person>') == ['.items: not a list']
    assert contract.problems('hot', 'PostSortType') == []
    assert contract.problems('Hot', 'PostSortType') == [": 'Hot' is no PostSortType"]
    resolved = {'type_': 'person', 'person': _person(), 'is_admin': False, 'banned': False}
    assert contract.problems(resolved, 'ResolveObjectView') == []
    assert contract.problems({**resolved, 'is_admin': None}, 'ResolveObjectView') == ['.is_admin: null']
    assert contract.problems({'type_': 'nope'}, 'PostCommentCombinedView') == \
        [".type_: 'nope' is no PostCommentCombinedView"]
    assert contract.problems([], 'Person') == ['.: not an object (Person)']
    assert contract.problems(3, 'string') == [': 3, not string'] and contract.problems('x', 'Map') == [': not an object']
    assert contract.problems(True, 'number') == [': True, not number']
    assert contract.problems(1, 'boolean') == [': 1, not boolean']
    with pytest.raises(AssertionError):
        contract.check({}, 'Person')


def test_a_type_outside_the_contract_is_a_mistake_in_the_test():
    with pytest.raises(KeyError):
        contract.problems({}, 'NoSuchType')
