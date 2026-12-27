"""The client-app gate (interop/apps/matrix.py), the feature catalog and the committed matrix."""
import copy
import json

import pytest

from interop.apps import matrix as gate
from interop.apps.matrix import (FEATURES, MATRIX, check_app, check_catalog, collect, compare, expectation, expectations,
                                 family_of, load_features, load_matrix, main, record, step_ids, summary, untried)

CATALOG = {
    'piefed': {'account': {'title': 'Account', 'summary': 's'}, 'comments': {'title': 'Comments', 'summary': 's'},
               'wiki': {'title': 'Wiki', 'summary': 's'}},
    'families': {
        'fam': {'title': 'Family', 'unreachable': {'wiki': 'no wikis'}, 'steps': [
            {'id': 'login', 'title': 'Sign in', 'check': 'c', 'piefed': ['account']},
            {'id': 'comment', 'title': 'Comment', 'check': 'c', 'piefed': ['comments'], 'needs': ['login']},
            {'id': 'edit', 'title': 'Edit', 'check': 'c', 'piefed': ['comments'], 'needs': ['comment']},
        ]},
    },
}
APP = {'platform': 'fam'}
UNSUPPORTED = {'outcome': 'unsupported', 'reason': 'no API'}


def _result(app, version='1.0', **steps):
    """One app's results: every step passed unless `steps` says otherwise."""
    return {'app': app, 'version': version,
            'steps': {step: {'outcome': steps.get(step, 'passed'), 'detail': ''} for step in ('login', 'comment', 'edit')}}


def _catalog(**changes):
    """A copy of CATALOG with parts of its one family replaced."""
    catalog = copy.deepcopy(CATALOG)
    for key, value in changes.items():
        catalog['families']['fam'][key] = value
    return catalog


def test_a_passing_app_with_no_expectations_is_clean():
    assert compare({'a': APP}, {'a': _result('a')}, CATALOG) == []


def test_a_failure_is_named_with_its_detail():
    result = _result('a', comment='failed')
    result['steps']['comment']['detail'] = 'AssertionError: no comment'
    assert compare({'a': APP}, {'a': result}, CATALOG) == ['a/comment: failed, expected passed: AssertionError: no comment']


def test_an_expected_gap_is_clean_and_blocks_what_needs_it():
    app = {**APP, 'expect': {'comment': UNSUPPORTED}}
    assert expectations(CATALOG, app)['edit'] == {'outcome': 'blocked', 'reason': 'needs comment'}
    assert compare({'a': app}, {'a': _result('a', comment='unsupported', edit='blocked')}, CATALOG) == []


def test_an_inapplicable_need_makes_its_dependents_inapplicable():
    app = {**APP, 'expect': {'login': {'outcome': 'inapplicable', 'reason': 'no accounts'}}}
    assert {sid: e['outcome'] for sid, e in expectations(CATALOG, app).items()} == \
        {'login': 'inapplicable', 'comment': 'inapplicable', 'edit': 'inapplicable'}
    assert expectation(CATALOG, app, 'edit')['reason'] == 'no accounts'
    assert set(untried(CATALOG, app)) == {'login', 'comment', 'edit'}


def test_a_default_covers_the_steps_not_listed():
    app = {**APP, 'expect': {'default': {'outcome': 'untested', 'reason': 'no driver'}, 'login': {'outcome': 'passed'}}}
    assert {sid: e['outcome'] for sid, e in expectations(CATALOG, app).items()} == \
        {'login': 'passed', 'comment': 'untested', 'edit': 'blocked'}


def test_an_expected_gap_that_now_passes_asks_for_the_matrix_to_change():
    app = {**APP, 'expect': {'edit': UNSUPPORTED}}
    assert compare({'a': app}, {'a': _result('a')}, CATALOG) == \
        ['a/edit: now passes, expected unsupported: update its expectation in matrix.json']


def test_an_app_that_did_not_run_fails_the_gate():
    assert compare({'a': APP}, {}, CATALOG) == ['a: no result (the app did not run)']


def test_a_step_that_did_not_run_is_missing():
    result = _result('a')
    del result['steps']['edit']
    assert compare({'a': APP}, {'a': result}, CATALOG) == ['a/edit: missing, expected passed']


def test_results_for_unknown_apps_and_steps_fail_the_gate():
    result = _result('a')
    result['steps']['dance'] = {'outcome': 'passed', 'detail': ''}
    assert compare({'a': APP}, {'a': result, 'b': _result('b')}, CATALOG) == \
        ['a/dance: a result for a step features.json does not name', 'b: a result for an app matrix.json does not name']


@pytest.mark.parametrize('expect, problem', [
    ({'dance': UNSUPPORTED}, 'a/dance: not a fam step (login, comment, edit)'),
    ({'login': {'outcome': 'unsupported'}}, 'a/login: the expectation has no reason'),
    ({'login': {'outcome': 'blocked', 'reason': 'r'}}, 'a/login: an expectation must be one of'),
    ({'login': UNSUPPORTED, 'comment': UNSUPPORTED}, 'a/comment: blocked by its needs (login), so it takes no'),
])
def test_malformed_expectations_fail_the_gate(expect, problem):
    found = compare({'a': {**APP, 'expect': expect}}, {'a': _result('a')}, CATALOG)
    assert any(line.startswith(problem) for line in found), found


def test_an_app_of_an_unknown_family_fails_the_gate():
    assert check_app(CATALOG, 'a', {'platform': 'nope'}) == ["a: family 'nope' is not in features.json"]


def test_family_overrides_platform():
    assert family_of({'platform': 'pixelfed', 'family': 'mastodon'}) == 'mastodon'
    assert family_of({'platform': 'pixelfed'}) == 'pixelfed'
    assert step_ids(CATALOG, {'platform': 'nope'}) == []


@pytest.mark.parametrize('change, problem', [
    ({'steps': [{'id': 'login', 'title': 't', 'check': 'c', 'piefed': ['account', 'comments'], 'needs': ['later']}]},
     'features: fam/login: needs later, which is not an earlier step'),
    ({'steps': [{'id': 'login', 'title': 't', 'check': 'c', 'piefed': ['account', 'comments']}] * 2},
     'features: fam/login: the id is used twice'),
    ({'steps': [{'id': 'default', 'title': 't', 'check': 'c', 'piefed': ['account', 'comments']}]},
     'features: fam/default: a step needs an id other than "default"'),
    ({'steps': [{'id': 'login', 'piefed': ['account', 'comments']}]}, 'features: fam/login: a step needs a title'),
    ({'steps': [{'id': 'login', 'title': 't', 'check': 'c', 'piefed': []}]}, 'features: fam/login: names no PieFed'),
    ({'steps': [{'id': 'login', 'title': 't', 'check': 'c', 'piefed': ['account', 'comments', 'nope']}]},
     'features: fam/login: nope is not a PieFed feature'),
    ({'unreachable': {}}, 'features: fam reaches wiki with no step, and does not say it is unreachable'),
    ({'unreachable': {'wiki': ''}}, 'features: fam unreachable wiki has no reason'),
    ({'unreachable': {'wiki': 'w', 'account': 'a'}}, 'features: fam unreachable account is reached by a step'),
    ({'unreachable': {'wiki': 'w', 'nope': 'n'}}, 'features: fam unreachable nope is not a PieFed feature'),
    ({'title': ''}, 'features: family fam has no title'),
])
def test_a_malformed_catalog_fails_the_gate(change, problem):
    found = check_catalog(_catalog(**change))
    assert any(line.startswith(problem) for line in found), found


def test_a_feature_needs_a_title_and_summary():
    catalog = copy.deepcopy(CATALOG)
    catalog['piefed']['wiki'] = {'title': 'Wiki'}
    assert check_catalog(catalog) == ['features: wiki needs a title and a summary']


def test_record_merges_steps_and_keeps_the_version(tmp_path):
    record('a', 'login', 'passed', version='2.0', results_dir=tmp_path)
    record('a', 'comment', 'failed', 'boom', results_dir=tmp_path)
    data = json.loads((tmp_path / 'a.json').read_text())
    assert data['version'] == '2.0'
    assert data['steps'] == {'login': {'outcome': 'passed', 'detail': ''}, 'comment': {'outcome': 'failed', 'detail': 'boom'}}


def test_record_caps_the_detail(tmp_path):
    record('a', 'login', 'failed', 'x' * 5000, results_dir=tmp_path)
    assert len(json.loads((tmp_path / 'a.json').read_text())['steps']['login']['detail']) == 2000


@pytest.mark.parametrize('step, outcome', [('', 'passed'), ('default', 'passed'), ('login', 'great')])
def test_record_refuses_unknown_names(tmp_path, step, outcome):
    with pytest.raises(ValueError):
        record('a', step, outcome, results_dir=tmp_path)


def test_collect_names_a_broken_result_file(tmp_path):
    (tmp_path / 'a.json').write_text(json.dumps(_result('a')))
    (tmp_path / 'b.json').write_text('{')
    results, problems = collect(tmp_path)
    assert list(results) == ['a'] and problems == ['b.json: not a result file']


def test_collect_without_a_results_dir_finds_nothing(tmp_path):
    assert collect(tmp_path / 'none') == ({}, [])


def test_summary_marks_a_surprise():
    text = summary({'a': APP}, {'a': _result('a', comment='failed')}, CATALOG)
    assert '## Family' in text and '| comment | **FAIL** (expected ok) |' in text and '| version | 1.0 |' in text


def test_summary_of_an_app_that_did_not_run_and_a_family_with_no_apps():
    catalog = _catalog()
    catalog['families']['empty'] = {'title': 'Empty', 'steps': [], 'unreachable': {}}
    text = summary({'a': APP}, {}, catalog)
    assert '| version | ? |' in text and '**missing** (expected ok)' in text and 'Empty' not in text


@pytest.fixture
def fake_gate(monkeypatch):
    """The gate reads APP and CATALOG instead of the committed files."""
    monkeypatch.setattr(gate, 'load_matrix', lambda: {'a': APP})
    monkeypatch.setattr(gate, 'load_features', lambda: CATALOG)


def test_main_exits_1_and_writes_the_summary(tmp_path, capsys, fake_gate):
    assert main([str(tmp_path)]) == 1
    assert 'a: no result' in capsys.readouterr().out and (tmp_path / 'summary.md').exists()


def test_main_without_a_results_dir_writes_no_summary(tmp_path, capsys, fake_gate):
    assert main([str(tmp_path / 'none')]) == 1
    assert not (tmp_path / 'none').exists()


def test_main_exits_0_when_every_app_matches(tmp_path, capsys, fake_gate):
    (tmp_path / 'a.json').write_text(json.dumps(_result('a')))
    assert main([str(tmp_path)]) == 0
    assert '0 problem(s)' in capsys.readouterr().out


def test_a_retried_app_is_named_but_is_no_problem(tmp_path, capsys, fake_gate):
    (tmp_path / 'a.json').write_text(json.dumps({**_result('a'), 'retried': {'comment': 'TimeoutError: slow'}}))
    assert main([str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert 'a: passed on retry; first try: comment: TimeoutError: slow' in out and '0 problem(s)' in out


def test_a_retried_app_with_a_problem_says_so(tmp_path, capsys, fake_gate):
    (tmp_path / 'a.json').write_text(json.dumps({**_result('a', comment='failed'), 'retried': {'comment': 'boom'}}))
    assert main([str(tmp_path)]) == 1
    assert 'a: retried; first try: comment: boom' in capsys.readouterr().out


def test_main_reads_the_default_results_dir(tmp_path, monkeypatch, capsys, fake_gate):
    monkeypatch.setattr(gate, 'RESULTS', tmp_path / 'none')
    assert main([]) == 1


def test_the_committed_catalog_and_matrix_are_well_formed():
    features, matrix = load_features(FEATURES), load_matrix(MATRIX)
    assert check_catalog(features) == []
    assert matrix
    results = {name: {'app': name, 'version': '1', 'steps': {sid: {'outcome': e['outcome'], 'detail': ''}
                                                             for sid, e in expectations(features, app).items()}}
               for name, app in matrix.items()}
    assert compare(matrix, results, features) == []
    for name, app in matrix.items():
        assert app.get('platform') in ('mastodon', 'lemmy', 'pixelfed', 'peertube', 'castopod'), name
        assert app.get('surface') in ('web', 'android', 'feed'), name
        assert sum(key in app for key in ('web', 'apk', 'rss')) == 1, f'{name}: one way to check it'
        if 'apk' in app:
            assert 'package' in app, name
