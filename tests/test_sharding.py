"""`--shard=I/N` (tests/sharding.py): the shares are disjoint, cover the suite, keep groups whole and come out the same
on every machine; and the recorded times that weight the split (tests/shard_times.json).
"""
import json

import pytest

from tests.sharding import add_times, assign_groups, kept, merge, parse_shard, read_times, weights


def group_of(nodeid):
    return nodeid.split('::', 1)[0]


SUITE = [f'tests/test_{name}.py::test_{number}'
         for name, size in [('big', 9), ('mid', 5), ('mid2', 5), ('small', 2), ('tiny', 1), ('one', 1)]
         for number in range(size)]


@pytest.mark.parametrize('value, expected', [(None, None), ('1/1', (1, 1)), ('2/4', (2, 4)), ('4/4', (4, 4))])
def test_parse_shard(value, expected):
    assert parse_shard(value) == expected


@pytest.mark.parametrize('value', ['', '0/4', '5/4', '1/0', '2', '2/', '/4', 'a/b', '-1/4', '2/4/6', ' 2/4'])
def test_parse_shard_refuses_anything_else(value):
    with pytest.raises(pytest.UsageError):
        parse_shard(value)


@pytest.mark.parametrize('count', [1, 2, 3, 4, 7])
def test_the_shares_are_disjoint_and_cover_the_suite(count):
    shares = [kept(SUITE, index, count, group_of) for index in range(1, count + 1)]
    assert sorted(nodeid for share in shares for nodeid in share) == sorted(SUITE)
    assert sum(len(share) for share in shares) == len(SUITE)


def test_a_group_is_never_split_and_order_is_kept():
    shares = [kept(SUITE, index, 3, group_of) for index in (1, 2, 3)]
    for share in shares:
        assert share == [nodeid for nodeid in SUITE if nodeid in share]
    owners = {group_of(nodeid): number for number, share in enumerate(shares) for nodeid in share}
    for number, share in enumerate(shares):
        assert all(owners[group_of(nodeid)] == number for nodeid in share)


def test_the_split_is_balanced_largest_first():
    # 9 | 5+2 | 5+1+1 : the largest group alone, then each next one to the lightest share
    assert assign_groups({'big': 9, 'mid': 5, 'mid2': 5, 'small': 2, 'tiny': 1, 'one': 1}, 3) == \
        {'big': 1, 'mid': 2, 'mid2': 3, 'small': 2, 'one': 3, 'tiny': 3}


def test_the_split_does_not_depend_on_collection_order():
    assert kept(SUITE, 2, 4, group_of) == kept(list(reversed(SUITE)), 2, 4, group_of)[::-1]


def test_more_shares_than_groups_leaves_some_empty():
    shares = [kept(['tests/test_a.py::t', 'tests/test_b.py::t'], index, 4, group_of) for index in (1, 2, 3, 4)]
    assert shares == [['tests/test_a.py::t'], ['tests/test_b.py::t'], [], []]


def test_recorded_seconds_outweigh_test_counts():
    # by count: big alone (9) against mid+small (7); by seconds the slow small module goes alone instead
    sizes = {'big': 9, 'mid': 5, 'small': 2}
    assert assign_groups(weights(sizes, {'big': 10.0, 'mid': 10.0, 'small': 30.0}), 2) == \
        {'small': 1, 'big': 2, 'mid': 2}


def test_an_unmeasured_group_weighs_its_count_at_the_measured_rate():
    assert weights({'old': 4, 'new': 3}, {'old': 8.0}) == {'old': 8.0, 'new': 6.0}   # 2 s a test
    assert weights({'a': 2, 'b': 3}, {}) == {'a': 2.0, 'b': 3.0}                      # nothing measured: counts
    assert weights({'a': 2}, {'gone': 5.0}) == {'a': 2.0}                             # a removed module's entry is unused


def test_the_split_with_times_still_covers_the_suite_once():
    times = {'tests/test_big.py': 1.0, 'tests/test_tiny.py': 50.0}
    shares = [kept(SUITE, index, 3, group_of, times) for index in (1, 2, 3)]
    assert sorted(nodeid for share in shares for nodeid in share) == sorted(SUITE)
    assert shares[0] == [nodeid for nodeid in SUITE if 'tiny' in nodeid]   # the slowest group alone


@pytest.mark.parametrize('text', [None, '', 'not json', '[1, 2]', '"x"'])
def test_an_unreadable_times_file_means_no_times(tmp_path, text):
    path = tmp_path / 'times.json'
    if text is not None:
        path.write_text(text)
    assert read_times(path) == {}


def test_only_sound_entries_are_read(tmp_path):
    path = tmp_path / 'times.json'
    path.write_text('{"a": 1.5, "b": 2, "c": -1, "d": "3", "e": true, "f": null}')
    assert read_times(path) == {'a': 1.5, 'b': 2.0}


def test_add_times_adds_to_what_is_there_and_rounds(tmp_path):
    path = tmp_path / 'sub' / 'times.json'
    add_times(path, {'b': 1.004, 'a': 2.0})
    add_times(path, {'a': 0.5})
    assert read_times(path) == {'a': 2.5, 'b': 1.0}
    assert list(json.loads(path.read_text())) == ['a', 'b']


def test_merge_is_the_union_of_the_shards(tmp_path):
    first, second, out = tmp_path / '1.json', tmp_path / '2.json', tmp_path / 'out.json'
    first.write_text('{"a": 1.0}')
    second.write_text('{"b": 2.0}')
    assert merge([str(first), str(second), str(tmp_path / 'missing.json')], out) == {'a': 1.0, 'b': 2.0}
    assert read_times(out) == {'a': 1.0, 'b': 2.0}
