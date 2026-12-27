"""Client-app gate: what each third-party app did against PieFed, step by step, diffed against what matrix.json says
it should do.

features.json is the catalog. It lists PieFed's user-facing features (`piefed`) and, for each family of apps (Lemmy,
Mastodon, Pixelfed, PeerTube and podcast apps), the steps every app of that family is driven through, in order. A
step names the PieFed features it reaches and the earlier steps it needs. `unreachable` names each PieFed feature that
no step of the family reaches, with the reason. matrix.json names every app, its family and what it is expected to do
at each step.

A test records an outcome per step with `record()`, into results/<app>.json, with the app version it ran. This
module's `main` then compares every app matrix.json names against its result. It exits 1, naming the app and step,
when

- the catalog is malformed: a step of unknown id, a need that is not an earlier step, a PieFed feature that no step of a
  family reaches and that is not unreachable either,
- an app has no result, or a result names an app matrix.json does not know,
- a step's outcome differs from its expectation, including an expected non-pass that now passes, so the matrix is
  updated when PieFed gains an API, an app gains a feature or a driver is written,
- an expectation is malformed or has no reason.

An app's expectations are `expect`: one per step id, and `default` for the steps not listed. Each non-pass carries a
`reason` (for the harness's readers) and may carry a `note`, the same said for a member, which help pages print. A step with no
expectation and no default must pass. A step one of whose needs is not expected to pass is expected to be `blocked`, or
`inapplicable` when that need is (an app with no accounts cannot comment either); writing an expectation for it is an
error, since the runner never tries it.

It also writes results/summary.md, the table of apps, versions and outcomes the run produced.
"""
import json
import sys
from pathlib import Path
from typing import Literal

Outcome = Literal['passed', 'failed', 'unsupported', 'blocked', 'inapplicable', 'untestable', 'untested']
# unsupported: the app has this feature but cannot use it against PieFed, because PieFed lacks the API it speaks: a
# documented gap, not a bug. blocked: not tried, because a step it needs did not pass. inapplicable: the app has no
# such feature. untestable: the app has the feature, but the harness cannot drive it (the reason says why). untested:
# no driver for the step yet. failed: a known failure, until it is fixed.
OUTCOMES = ('passed', 'failed', 'unsupported', 'blocked', 'inapplicable', 'untestable', 'untested')
NON_PASS = OUTCOMES[1:]
# what an expectation may say: blocked is derived from the needs, never written
EXPECTABLE = ('passed', 'failed', 'unsupported', 'inapplicable', 'untestable', 'untested')

HERE = Path(__file__).parent
MATRIX = HERE / 'matrix.json'
FEATURES = HERE / 'features.json'
RESULTS = HERE / 'results'


def load_matrix(path: Path = MATRIX) -> dict[str, dict]:
    """The apps of matrix.json, by name."""
    return json.loads(path.read_text())['apps']


def load_features(path: Path = FEATURES) -> dict:
    """The catalog, features.json."""
    return json.loads(path.read_text())


def family_of(app: dict) -> str:
    """The family whose steps the app runs: `family` if it names one (an app of one platform that speaks another's
    API), else its platform."""
    return app.get('family') or app.get('platform', '')


def steps_of(features: dict, app: dict) -> list[dict]:
    """The steps the app is driven through, in order."""
    return features['families'].get(family_of(app), {}).get('steps', [])


def step_ids(features: dict, app: dict) -> list[str]:
    """Their ids."""
    return [step['id'] for step in steps_of(features, app)]


def check_catalog(features: dict) -> list[str]:
    """What is wrong with features.json itself."""
    problems = []
    piefed = features.get('piefed', {})
    for key, feature in piefed.items():
        if not feature.get('title') or not feature.get('summary'):
            problems.append(f'features: {key} needs a title and a summary')
    for family, entry in features.get('families', {}).items():
        if not entry.get('title'):
            problems.append(f'features: family {family} has no title')
        seen, reached = [], set()
        for step in entry.get('steps', []):
            sid = step.get('id', '')
            where = f'features: {family}/{sid}'
            if not sid or sid == 'default':
                problems.append(f'{where}: a step needs an id other than "default"')
            if sid in seen:
                problems.append(f'{where}: the id is used twice')
            if not step.get('title') or not step.get('check'):
                problems.append(f'{where}: a step needs a title and a check')
            for need in step.get('needs', []):
                if need not in seen:
                    problems.append(f'{where}: needs {need}, which is not an earlier step')
            if not step.get('piefed'):
                problems.append(f'{where}: names no PieFed feature')
            for key in step.get('piefed', []):
                if key not in piefed:
                    problems.append(f'{where}: {key} is not a PieFed feature')
            reached.update(step.get('piefed', []))
            seen.append(sid)
        unreachable = entry.get('unreachable', {})
        for key, reason in unreachable.items():
            if key not in piefed:
                problems.append(f'features: {family} unreachable {key} is not a PieFed feature')
            elif key in reached:
                problems.append(f'features: {family} unreachable {key} is reached by a step')
            elif not reason:
                problems.append(f'features: {family} unreachable {key} has no reason')
        for key in sorted(set(piefed) - reached - set(unreachable)):
            problems.append(f'features: {family} reaches {key} with no step, and does not say it is unreachable')
    return problems


def expectations(features: dict, app: dict) -> dict[str, dict]:
    """Every step's expected outcome and reason, in order: the app's own, its default, or passed; and blocked for a step
    one of whose needs is not expected to pass."""
    own = app.get('expect', {})
    resolved = {}
    for step in steps_of(features, app):
        sid = step['id']
        unmet = [need for need in step.get('needs', []) if resolved[need]['outcome'] != 'passed']
        absent = [need for need in unmet if resolved[need]['outcome'] == 'inapplicable']
        if absent:
            resolved[sid] = {'outcome': 'inapplicable', 'reason': resolved[absent[0]]['reason']}
        elif unmet:
            resolved[sid] = {'outcome': 'blocked', 'reason': f'needs {", ".join(unmet)}'}
        else:
            resolved[sid] = dict(own.get(sid) or own.get('default') or {'outcome': 'passed'})
    return resolved


def expectation(features: dict, app: dict, step: str) -> dict:
    """One step's expected outcome and reason."""
    return expectations(features, app)[step]


def untried(features: dict, app: dict) -> dict[str, dict]:
    """The steps the runner records without trying (inapplicable and untestable ones), with their reasons."""
    return {sid: e for sid, e in expectations(features, app).items() if e['outcome'] in ('inapplicable', 'untestable')}


def check_app(features: dict, name: str, app: dict) -> list[str]:
    """What is wrong with one app's entry in matrix.json."""
    problems = []
    family = family_of(app)
    if family not in features.get('families', {}):
        return [f'{name}: family {family!r} is not in features.json']
    ids = step_ids(features, app)
    resolved = expectations(features, app)
    needs = {step['id']: step.get('needs', []) for step in steps_of(features, app)}
    for sid, expected in app.get('expect', {}).items():
        if sid != 'default' and sid not in ids:
            problems.append(f'{name}/{sid}: not a {family} step ({", ".join(ids)})')
            continue
        outcome = expected.get('outcome')
        if outcome not in EXPECTABLE:
            problems.append(f'{name}/{sid}: an expectation must be one of {", ".join(EXPECTABLE)}')
        elif outcome != 'passed' and not expected.get('reason'):
            problems.append(f'{name}/{sid}: the expectation has no reason')
        elif sid != 'default' and any(resolved[need]['outcome'] != 'passed' for need in needs[sid]):
            problems.append(f'{name}/{sid}: {resolved[sid]["outcome"]} by its needs ({", ".join(needs[sid])}), so '
                            f'it takes no expectation of its own')
    return problems


def record(app: str, step: str, outcome: Outcome, detail: str = '', version: str | None = None,
           results_dir: Path = RESULTS) -> None:
    """Merge one step's outcome into results/<app>.json. `version` is set once known (the first step that knows it)."""
    if not step or step == 'default':
        raise ValueError(f'unknown step {step!r}')
    if outcome not in OUTCOMES:
        raise ValueError(f'unknown outcome {outcome!r}')
    results_dir.mkdir(parents=True, exist_ok=True)
    path = results_dir / f'{app}.json'
    result = json.loads(path.read_text()) if path.exists() else {'app': app, 'version': None, 'steps': {}}
    if version:
        result['version'] = version
    result['steps'][step] = {'outcome': outcome, 'detail': detail[:2000]}
    path.write_text(json.dumps(result, indent=2, sort_keys=True) + '\n')


def collect(results_dir: Path = RESULTS) -> tuple[dict[str, dict], list[str]]:
    """The results of a run, by app, and the files there that are no result."""
    results, problems = {}, []
    for path in sorted(results_dir.glob('*.json')) if results_dir.is_dir() else []:
        try:
            result = json.loads(path.read_text())
            results[result['app']] = result
        except (ValueError, KeyError, TypeError):
            problems.append(f'{path.name}: not a result file')
    return results, problems


def compare(matrix: dict[str, dict], results: dict[str, dict], features: dict) -> list[str]:
    """Every difference between what the run did and what matrix.json says, plus what is malformed in either file. An
    empty list passes the gate."""
    problems = check_catalog(features)
    for name, app in matrix.items():
        app_problems = check_app(features, name, app)
        problems += app_problems
        if app_problems:
            continue
        result = results.get(name)
        if result is None:
            problems.append(f'{name}: no result (the app did not run)')
            continue
        for sid, expected in expectations(features, app).items():
            want = expected['outcome']
            got = result['steps'].get(sid, {}).get('outcome', 'missing')
            if got == want:
                continue
            detail = result['steps'].get(sid, {}).get('detail', '')
            if want != 'passed' and got == 'passed':
                problems.append(f'{name}/{sid}: now passes, expected {want}: update its expectation in matrix.json')
            else:
                problems.append(f'{name}/{sid}: {got}, expected {want}' + (f': {detail}' if detail else ''))
        for sid in sorted(set(result['steps']) - set(step_ids(features, app))):
            problems.append(f'{name}/{sid}: a result for a step features.json does not name')
    for name in sorted(set(results) - set(matrix)):
        problems.append(f'{name}: a result for an app matrix.json does not name')
    return problems


SYMBOL = {'passed': 'ok', 'failed': 'FAIL', 'unsupported': 'unsup', 'blocked': 'blocked', 'inapplicable': 'n/a',
          'untestable': 'untestable', 'untested': 'untested', 'missing': 'missing'}


def summary(matrix: dict[str, dict], results: dict[str, dict], features: dict) -> str:
    """One table per family: its steps down, its apps across, each cell the outcome (marked when unexpected)."""
    lines = []
    for family, entry in features['families'].items():
        names = sorted(name for name, app in matrix.items() if family_of(app) == family)
        if not names:
            continue
        lines += [f'## {entry["title"]}', '', '| Step | ' + ' | '.join(names) + ' |',
                  '|---|' + '---|' * len(names),
                  '| version | ' + ' | '.join(str(results.get(n, {}).get('version') or '?') for n in names) + ' |']
        for step in entry['steps']:
            cells = []
            for name in names:
                got = results.get(name, {}).get('steps', {}).get(step['id'], {}).get('outcome', 'missing')
                want = expectations(features, matrix[name]).get(step['id'], {}).get('outcome')
                cells.append(SYMBOL[got] if got == want else f'**{SYMBOL[got]}** (expected {SYMBOL.get(want, want)})')
            lines.append(f'| {step["id"]} | ' + ' | '.join(cells) + ' |')
        lines.append('')
    return '\n'.join(lines)


def main(argv: list[str]) -> int:
    """The gate: print the problems and the retried apps, write summary.md, and return the exit code. An argument names
    another results folder."""
    results_dir = Path(argv[0]) if argv else RESULTS
    matrix, features = load_matrix(), load_features()
    results, problems = collect(results_dir)
    problems += compare(matrix, results, features)
    if results_dir.is_dir():
        (results_dir / 'summary.md').write_text(summary(matrix, results, features))
    for problem in problems:
        print(problem)
    for name, result in sorted(results.items()):
        if result.get('retried'):
            first = '; '.join(f'{step}: {detail}' for step, detail in sorted(result['retried'].items()))
            outcome = 'retried' if any(problem.startswith(f'{name}/') for problem in problems) else 'passed on retry'
            print(f'{name}: {outcome}; first try: {first}'[:400])
    print(f'apps: {len(matrix)} in the matrix, {len(results)} ran, {len(problems)} problem(s)')
    return 1 if problems else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
