"""Running an app's steps in order and recording each (matrix.record).

A driver is an object with one method per step it can drive, named after the step's id (`vote-post` is
`vote_post`), each returning an optional detail and raising AssertionError (or a timeout) when the app did not do it.
Before every try of a step the runner calls the driver's `start(step)`, if it has one, which puts the app back on its
first screen (an Android app started afresh, a web app's page loaded again), so that no step depends on where the last
one left the app. A step is

- `blocked` when a step it needs did not pass, and not tried (`inapplicable` when that need is),
- `inapplicable` or `untestable` as matrix.json expects, and not tried,
- `untested` when the driver has no method for it,
- `unsupported` when its method raises Unsupported (an API PieFed does not serve yet),
- `failed` when its method raises anything else twice: after a first failure the driver's `recover(step)`, if it has
  one, runs (a reinstall, a fresh browser context) and the step is tried once more, unless `recover` itself raises,
  which fails the step. Under a loaded host an app's own
  screens can miss a wait, which a second go rules out. The result's `retried` says which
  steps needed a second go and how they first failed, so the gate shows flakiness without failing on it.
"""
import json
from collections.abc import Callable
from pathlib import Path

from interop.apps.matrix import RESULTS, expectations, load_features, record, steps_of


class Unsupported(Exception):
    """Raised by a driver whose step needs an API PieFed does not serve yet: recorded `unsupported`, with the reason."""


def method_for(driver, step: str) -> Callable[[], str | None] | None:
    """The driver's method for a step, or None when it has none."""
    found = getattr(driver, step.replace('-', '_'), None)
    return found if callable(found) else None


def _try(driver, step: str, act: Callable[[], str | None]) -> tuple[str, str]:
    """One try of a step: its outcome and detail. Nothing it raises gets out, so one app's failure cannot end the run.
    """
    try:
        start = getattr(driver, 'start', None)
        if callable(start):
            start(step)
        return 'passed', act() or ''
    except Unsupported as missing:
        return 'unsupported', str(missing)
    except Exception as error:
        return 'failed', f'{type(error).__name__}: {error}'


def run(name: str, app: dict, driver, features: dict | None = None, version: str | None = None,
        on_failure: Callable[[str], None] | None = None, results_dir: Path = RESULTS) -> dict[str, str]:
    """Every step of the app's family, in order. `on_failure(label)` captures evidence of a failed try (a screenshot),
    labelled `<step>-try1` for a first try and `<step>` for the second. Returns each step's outcome."""
    features = features if features is not None else load_features()
    expected = expectations(features, app)
    outcomes, retried = {}, {}

    def evidence(label):
        if on_failure is not None:
            try:
                on_failure(label)
            except Exception:   # evidence is best effort: the outcome is recorded either way
                pass

    for step in steps_of(features, app):
        sid = step['id']
        unmet = [need for need in step.get('needs', []) if outcomes.get(need) != 'passed']
        if unmet and expected[sid]['outcome'] == 'inapplicable':
            outcome, detail = 'inapplicable', expected[sid]['reason']
        elif unmet:
            outcome, detail = 'blocked', 'needs ' + ', '.join(f'{need} ({outcomes.get(need)})' for need in unmet)
        elif expected[sid]['outcome'] in ('inapplicable', 'untestable'):
            outcome, detail = expected[sid]['outcome'], expected[sid]['reason']
        elif (act := method_for(driver, sid)) is None:
            outcome, detail = 'untested', 'the harness has no driver for this step yet'
        else:
            outcome, detail = _try(driver, sid, act)
            if outcome == 'failed':
                evidence(f'{sid}-try1')
                retried[sid] = detail
                recover = getattr(driver, 'recover', None)
                try:
                    if callable(recover):
                        recover(sid)
                    outcome, detail = _try(driver, sid, act)
                except Exception as error:
                    outcome, detail = 'failed', f'recovering failed: {type(error).__name__}: {error}'
                if outcome == 'failed':
                    evidence(sid)
        outcomes[sid] = outcome
        record(name, sid, outcome, detail, version=version, results_dir=results_dir)
    if retried:
        path = results_dir / f'{name}.json'
        result = json.loads(path.read_text())
        result['retried'] = retried
        path.write_text(json.dumps(result, indent=2, sort_keys=True) + '\n')
    return outcomes
