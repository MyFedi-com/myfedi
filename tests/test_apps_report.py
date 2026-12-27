"""interop/apps/report.py: the behavior matrix, written from matrix.json and features.json."""
import pytest

from interop.apps import report
from interop.apps.matrix import load_features, load_matrix

CATALOG = {
    'piefed': {'account': {'title': 'Account', 'summary': 's'}, 'comments': {'title': 'Comments', 'summary': 's'},
               'votes': {'title': 'Votes', 'summary': 's'}, 'saved': {'title': 'Saved', 'summary': 's'},
               'wiki': {'title': 'Wiki | pages', 'summary': 's'}},
    'families': {
        'fam': {'title': 'Family', 'unreachable': {'wiki': 'no wikis'}, 'steps': [
            {'id': 'login', 'title': 'Sign in', 'check': 'c', 'piefed': ['account']},
            {'id': 'comment', 'title': 'Comment', 'check': 'c', 'piefed': ['comments'], 'needs': ['login']},
            {'id': 'reply', 'title': 'Reply', 'check': 'c', 'piefed': ['comments'], 'needs': ['login']},
            {'id': 'vote', 'title': 'Vote', 'check': 'c', 'piefed': ['votes'], 'needs': ['login']},
            {'id': 'downvote', 'title': 'Downvote', 'check': 'c', 'piefed': ['votes'], 'needs': ['login']},
            {'id': 'save', 'title': 'Save', 'check': 'c', 'piefed': ['saved'], 'needs': ['login']},
        ]},
        'other': {'title': 'Nobody', 'unreachable': {}, 'steps': []},
    },
}
APP = {'platform': 'fam', 'expect': {
    'reply': {'outcome': 'untested', 'reason': 'no driver'},
    'downvote': {'outcome': 'unsupported', 'reason': 'no downvotes'},
    'save': {'outcome': 'failed', 'reason': 'a bug'}}}


def test_access_from_the_steps_that_reach_each_feature():
    found = report.access(CATALOG, APP)
    assert {key: value['status'] for key, value in found.items()} == \
        {'account': 'yes', 'comments': 'yes*', 'votes': 'partly', 'saved': 'no', 'wiki': 'no'}
    assert found['votes']['reason'] == 'downvote: no downvotes'
    assert found['wiki'] == {'status': 'no', 'steps': [], 'reason': 'no wikis'}
    assert found['votes']['steps'][0] == ('vote', {'outcome': 'passed'})


def test_access_untested_when_nothing_that_reaches_it_has_run():
    app = {'platform': 'fam', 'expect': {'default': {'outcome': 'untested', 'reason': 'no driver'},
                                         'login': {'outcome': 'passed'}}}
    assert report.access(CATALOG, app)['comments']['status'] == 'untested'


def test_app_report_lists_every_step_with_its_outcome():
    found = report.app_report(CATALOG, 'a', APP)
    assert found['name'] == 'a' and found['family'] == 'fam'
    assert [(s['id'], s['outcome']) for s in found['steps']] == [
        ('login', 'passed'), ('comment', 'passed'), ('reply', 'untested'), ('vote', 'passed'),
        ('downvote', 'unsupported'), ('save', 'failed')]
    assert found['steps'][4]['reason'] == 'no downvotes' and found['steps'][0]['title'] == 'Sign in'


def test_render_has_both_tables_and_the_notes():
    text = report.render({'a': APP, 'b': {'platform': 'fam'}}, CATALOG)
    assert '## Family' in text and 'Nobody' not in text
    assert '| Step | a | b |' in text and '| Downvote | gap | yes |' in text and '| Save | FAILS | yes |' in text
    assert '| Wiki \\| pages | no | no |' in text
    assert '- Wiki \\| pages: no app of the family reaches it: no wikis.' in text
    assert '- **a**:' in text and '  - Save: FAILS, a bug' in text and 'Reply: untested' not in text
    assert '- **b**:' not in text


@pytest.fixture
def behavior(tmp_path, monkeypatch):
    """The report reads APP and CATALOG, and writes to a temporary file, whose path this gives."""
    monkeypatch.setattr(report, 'BEHAVIOR', tmp_path / 'BEHAVIOR.md')
    monkeypatch.setattr(report, 'load_matrix', lambda: {'a': APP})
    monkeypatch.setattr(report, 'load_features', lambda: CATALOG)
    return tmp_path / 'BEHAVIOR.md'


def test_main_writes_and_checks(behavior, capsys):
    assert report.main(['--check']) == 1 and 'out of date' in capsys.readouterr().out
    assert report.main([]) == 0 and behavior.exists()
    assert report.main(['--check']) == 0
    behavior.write_text('stale')
    assert report.main(['--check']) == 1


def test_the_committed_behavior_matrix_is_current():
    assert report.BEHAVIOR.read_text() == report.render(load_matrix(), load_features()), \
        'interop/apps/BEHAVIOR.md is out of date: run python3 -m interop.apps.report'
