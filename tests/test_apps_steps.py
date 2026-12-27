"""interop/apps/steps.py: one app's steps run in order, each recorded."""
import json

import pytest

from interop.apps import steps

CATALOG = {
    'piefed': {'account': {'title': 'Account', 'summary': 's'}},
    'families': {'fam': {'title': 'Family', 'unreachable': {}, 'steps': [
        {'id': 'login', 'title': 't', 'check': 'c', 'piefed': ['account']},
        {'id': 'vote-post', 'title': 't', 'check': 'c', 'piefed': ['account'], 'needs': ['login']},
        {'id': 'edit', 'title': 't', 'check': 'c', 'piefed': ['account'], 'needs': ['vote-post']},
        {'id': 'other', 'title': 't', 'check': 'c', 'piefed': ['account']},
    ]}},
}
APP = {'platform': 'fam'}


class Driver:
    """A driver whose steps are the keyword arguments: a value is returned and an exception raised. A list holds one
    outcome for each try.
    """

    def __init__(self, **steps):
        self.calls, self.steps = [], steps

    def __getattr__(self, name):
        if name not in self.steps:
            raise AttributeError(name)

        def act():
            self.calls.append(name)
            outcome = self.steps[name]
            if isinstance(outcome, list):
                outcome = outcome.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        return act


@pytest.fixture
def run(tmp_path):
    """Run the steps of an app with a driver, and return the recorded result."""
    def go(driver, app=APP, **kwargs):
        steps.run('a', app, driver, features=CATALOG, version='1.2', results_dir=tmp_path, **kwargs)
        return json.loads((tmp_path / 'a.json').read_text())
    return go


def outcomes(data):
    return {step: s['outcome'] for step, s in data['steps'].items()}


def test_every_step_passes_with_its_detail(run):
    data = run(Driver(login='in', vote_post=None, edit='edited', other='o'))
    assert data['version'] == '1.2' and 'retried' not in data
    assert {s: v['detail'] for s, v in data['steps'].items()} == {'login': 'in', 'vote-post': '', 'edit': 'edited',
                                                                  'other': 'o'}
    assert set(outcomes(data).values()) == {'passed'}


def test_a_step_with_no_method_is_untested_and_blocks_what_needs_it(run):
    data = run(Driver(login='in', other='o'))
    assert outcomes(data) == {'login': 'passed', 'vote-post': 'untested', 'edit': 'blocked', 'other': 'passed'}
    assert data['steps']['edit']['detail'] == 'needs vote-post (untested)'


def test_a_failure_is_tried_again_after_recovering(run):
    recovered, captured = [], []
    driver = Driver(login='in', vote_post=[AssertionError('slow'), 'voted'], edit='e', other='o')
    driver.steps['recover'] = None
    driver.recover = recovered.append
    data = run(driver, on_failure=captured.append)
    assert outcomes(data)['vote-post'] == 'passed' and data['retried'] == {'vote-post': 'AssertionError: slow'}
    assert recovered == ['vote-post'] and captured == ['vote-post-try1']


def test_a_step_that_fails_twice_fails_and_blocks_only_what_needs_it(run):
    captured = []
    data = run(Driver(login='in', vote_post=AssertionError('no vote'), edit='e', other='o'), on_failure=captured.append)
    assert outcomes(data) == {'login': 'passed', 'vote-post': 'failed', 'edit': 'blocked', 'other': 'passed'}
    assert data['steps']['vote-post']['detail'] == 'AssertionError: no vote'
    assert captured == ['vote-post-try1', 'vote-post']


def test_a_recovery_that_fails_is_the_steps_failure(run):
    driver = Driver(login=[AssertionError('slow'), 'in'], other='o')

    def recover(step):
        raise RuntimeError('no reinstall')
    driver.recover = recover
    data = run(driver)
    assert outcomes(data)['login'] == 'failed'
    assert data['steps']['login']['detail'] == 'recovering failed: RuntimeError: no reinstall'


def test_start_runs_before_every_try_and_its_failure_is_the_steps(run):
    started = []
    driver = Driver(login='in', other='o')

    def start(step):
        started.append(step)
        if step == 'other':
            raise TimeoutError('no launch')
    driver.start = start
    data = run(driver)
    assert started == ['login', 'other', 'other'] and outcomes(data)['other'] == 'failed'


def test_evidence_that_fails_does_not_hide_the_outcome(run):
    def boom(label):
        raise RuntimeError('no screen')
    data = run(Driver(login=TimeoutError('slow')), on_failure=boom)
    assert outcomes(data)['login'] == 'failed'


def test_inapplicable_and_untestable_steps_are_not_run(run):
    app = {**APP, 'expect': {'login': {'outcome': 'inapplicable', 'reason': 'no accounts'},
                             'other': {'outcome': 'untestable', 'reason': 'Play only'}}}
    driver = Driver(login='in', vote_post='v', other='o')
    data = run(driver, app=app)
    assert outcomes(data) == {'login': 'inapplicable', 'vote-post': 'inapplicable', 'edit': 'inapplicable',
                              'other': 'untestable'}
    assert data['steps']['vote-post']['detail'] == 'no accounts' and driver.calls == []


def test_an_unsupported_step_is_recorded_so_without_a_retry(run):
    captured = []
    data = run(Driver(login='in', vote_post=steps.Unsupported('no votes yet'), other='o'), on_failure=captured.append)
    assert outcomes(data) == {'login': 'passed', 'vote-post': 'unsupported', 'edit': 'blocked', 'other': 'passed'}
    assert data['steps']['vote-post']['detail'] == 'no votes yet' and captured == []


def test_method_for_ignores_attributes_that_are_not_steps():
    driver = Driver()
    driver.login = 'not callable'
    assert steps.method_for(driver, 'login') is None
    assert steps.method_for(Driver(vote_post=1), 'vote-post') is not None


def test_the_catalog_defaults_to_the_committed_one(tmp_path, monkeypatch):
    monkeypatch.setattr(steps, 'load_features', lambda: CATALOG)
    steps.run('a', APP, Driver(login='in'), results_dir=tmp_path)
    assert json.loads((tmp_path / 'a.json').read_text())['steps']['login']['outcome'] == 'passed'
