"""The app behavior matrix (BEHAVIOR.md), written from matrix.json and features.json alone.

The gate (matrix.py) passes only when every app did at every step what matrix.json expects, so matrix.json is what the
apps do, and this document says it two ways for each family of apps:

- what each app does: every step of the family, with each app's outcome;
- what each app reaches of PieFed: every PieFed feature, and whether the app can use it (yes, partly, no, untested),
  from the outcomes of the steps that reach it, or the family's reason why none can.

    python3 -m interop.apps.report           write interop/apps/BEHAVIOR.md
    python3 -m interop.apps.report --check   exit 1 if BEHAVIOR.md is not what matrix.json and features.json say

`access` and `app_report` are also what a deployment's help pages are written from.
"""
import sys
from pathlib import Path

from interop.apps.matrix import HERE, expectations, family_of, load_features, load_matrix, steps_of

BEHAVIOR = HERE / 'BEHAVIOR.md'

LABEL = {'passed': 'yes', 'failed': 'FAILS', 'unsupported': 'gap', 'blocked': 'blocked', 'inapplicable': 'n/a',
         'untestable': "can't test", 'untested': 'untested'}
LEGEND = [
    ('yes', 'the app does it against PieFed, and PieFed has the result'),
    ('FAILS', 'a known failure, a bug to fix'),
    ('gap', 'the app has the feature, but PieFed does not serve the API it uses yet'),
    ('n/a', 'the app has no such feature'),
    ("can't test", 'the app has it, but the harness cannot drive it (see the note)'),
    ('untested', 'no driver for this step yet'),
    ('blocked', 'not tried, because a step it needs did not pass'),
]
NOT_YET = ('untested', 'untestable', 'blocked')


def access(features: dict, app: dict) -> dict[str, dict]:
    """For every PieFed feature: `status` (yes; yes* when the steps that reach it and have run pass but some have not
    run yet; partly when some pass and some cannot; no; untested), the steps of the family that reach it with
    their expected outcomes, and `reason` when the status is not yes."""
    family = features['families'][family_of(app)]
    expected = expectations(features, app)
    found = {}
    for key in features['piefed']:
        steps = [(step['id'], expected[step['id']]) for step in steps_of(features, app) if key in step['piefed']]
        if not steps:
            found[key] = {'status': 'no', 'steps': [], 'reason': family['unreachable'].get(key, '')}
            continue
        passed = [sid for sid, e in steps if e['outcome'] == 'passed']
        others = [(sid, e) for sid, e in steps if e['outcome'] != 'passed']
        if not others:
            status = 'yes'
        elif passed and all(e['outcome'] in NOT_YET for _, e in others):
            status = 'yes*'
        elif passed:
            status = 'partly'
        elif all(e['outcome'] in NOT_YET for _, e in others):
            status = 'untested'
        else:
            status = 'no'
        reason = '; '.join(f'{sid}: {e["reason"]}' for sid, e in others if e.get('reason'))
        found[key] = {'status': status, 'steps': steps, 'reason': reason}
    return found


def app_report(features: dict, name: str, app: dict) -> dict:
    """One app: its family, each step with its title, check, outcome and reason, and its access to PieFed."""
    expected = expectations(features, app)
    return {
        'name': name,
        'family': family_of(app),
        'steps': [{'id': step['id'], 'title': step['title'], 'check': step['check'], 'piefed': step['piefed'],
                   **expected[step['id']]} for step in steps_of(features, app)],
        'access': access(features, app),
    }


def _cell(text: str) -> str:
    """Text made safe for a Markdown table cell."""
    return text.replace('|', '\\|').replace('\n', ' ')


def render(matrix: dict[str, dict], features: dict) -> str:
    """The whole of BEHAVIOR.md."""
    lines = ['# Client-app behavior matrix', '',
             'Written by `python3 -m interop.apps.report` from `matrix.json` and `features.json`; do not edit by hand. '
             'The gate (`python3 -m interop.apps.matrix`, after `interop/run.sh apps`) passes only when every app does '
             'what this says, so it is what the newest release of each app did in the last passing run.', '',
             'Each family has two tables. **What each app does** lists the steps the harness drives every app of the '
             'family through, through the app\'s own screens. **What each app reaches** lists PieFed\'s features and '
             'whether the app can use them: yes (every step that reaches it passes), yes* (those that ran pass, but '
             'some have not run yet), partly (some pass, others cannot), no (none can, or the family cannot reach it '
             'at all), or untested (no step that reaches it has run yet). The notes under each family give the '
             'reason for every outcome that is not yes, blocked or untested.', '',
             '| Outcome | Meaning |', '|---|---|']
    lines += [f'| {label} | {meaning} |' for label, meaning in LEGEND]
    lines.append('')
    for family, entry in features['families'].items():
        names = sorted(name for name, app in matrix.items() if family_of(app) == family)
        if not names:
            continue
        reports = {name: app_report(features, name, matrix[name]) for name in names}
        lines += [f'## {entry["title"]}', '', '### What each app does', '',
                  '| Step | ' + ' | '.join(names) + ' |', '|---|' + '---|' * len(names)]
        for index, step in enumerate(entry['steps']):
            cells = [LABEL[reports[name]['steps'][index]['outcome']] for name in names]
            lines.append(f'| {_cell(step["title"])} | ' + ' | '.join(cells) + ' |')
        lines += ['', '### What each app reaches of PieFed', '',
                  '| Feature | ' + ' | '.join(names) + ' |', '|---|' + '---|' * len(names)]
        for key, feature in features['piefed'].items():
            cells = [reports[name]['access'][key]['status'] for name in names]
            lines.append(f'| {_cell(feature["title"])} | ' + ' | '.join(cells) + ' |')
        lines += ['', '### Notes', '']
        lines += [f'- {_cell(features["piefed"][key]["title"])}: no app of the family reaches it: {reason}.'
                  for key, reason in entry['unreachable'].items()]
        for name in names:
            notes = [f'{step["title"]}: {LABEL[step["outcome"]]}, {step["reason"]}' for step in reports[name]['steps']
                     if step['outcome'] not in ('passed', 'blocked', 'untested')]
            if notes:
                lines.append(f'- **{name}**:')
                lines += [f'  - {_cell(note)}' for note in notes]
        lines.append('')
    return '\n'.join(lines)


def main(argv: list[str]) -> int:
    """Write BEHAVIOR.md, or with --check only say whether it is up to date."""
    text = render(load_matrix(), load_features())
    if argv[:1] == ['--check']:
        if not BEHAVIOR.exists() or BEHAVIOR.read_text() != text:
            print('BEHAVIOR.md is out of date: run python3 -m interop.apps.report')
            return 1
        return 0
    BEHAVIOR.write_text(text)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
