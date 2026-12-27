"""The atheris-free half of a fuzz campaign: target selection, libFuzzer argv and the test app.

It is apart from tests/fuzz/run_campaign.py so that collected tests can check it without importing atheris, whose
instrumentation would mix with the coverage run. tests/test_fuzz_registry.py fails if a collected test imports
run_campaign. run_campaign imports this module inside instrument_imports(), which is what instruments the targets.
"""

import math
import os

from tests.fuzz.targets import REGISTRY

TARGETS = REGISTRY


WORK_ROOT = 'tests/fuzz/.work'
CORPUS_ROOT = 'tests/fuzz/corpus'


def default_timeout_seconds(budget_ms: int) -> int:
    """libFuzzer -timeout for a budgeted target: ten times its replay budget.

    Looser than the replay because the fuzzer runs instrumented, so a timeout artifact means "pathologically slow".
    Rounded up to whole seconds and never 0, which libFuzzer reads as no timeout.
    """
    return max(1, math.ceil(budget_ms * 10 / 1000))


def _flag_name(argument: str) -> str:
    """'-timeout=5' -> 'timeout'. libFuzzer flags are all -name=value."""
    return argument.lstrip('-').partition('=')[0]


def campaign_argv(program: str, target, user_args) -> list[str]:
    """The argv handed to atheris.Setup for one target.

    A default is dropped when the caller passed the same flag, instead of relying on libFuzzer letting the last one
    win. tests/fuzz/smoke.py passes its own -artifact_prefix this way, so a smoke run never writes into the committed
    corpus.
    """
    committed = f'{CORPUS_ROOT}/{target.name}'

    # libFuzzer writes every coverage-increasing unit into the first corpus directory and only reads the rest. So the
    # gitignored work directory comes first, kept between runs so the next campaign starts from its coverage, and the
    # committed corpus stays the inputs people chose.
    work = os.path.join(WORK_ROOT, target.name)

    # A property violation is written under -artifact_prefix, in the committed corpus, so the corpus replay picks it
    # up. Give it a telling name before committing it.
    defaults = [f'-artifact_prefix={committed}/']

    # libFuzzer's own default is 1200 s, which no campaign would reach.
    if target.budget_ms is not None:
        defaults.append(f'-timeout={default_timeout_seconds(target.budget_ms)}')

    supplied = {_flag_name(argument) for argument in user_args if argument.startswith('-')}
    defaults = [flag for flag in defaults if _flag_name(flag) not in supplied]
    return [program, work, committed] + defaults + list(user_args)


def build_test_app():
    """The Flask app a needs_app target runs inside, built as the suite builds it.

    The imports are local so other targets never pay for them, and so that run_campaign, which calls this inside
    instrument_imports(), instruments the blueprints create_app() loads. No database is touched, and no check may
    need one.
    """
    from app import create_app
    from tests.conftest import TestConfig
    return create_app(TestConfig)


def select_target(argv):
    """The Target argv[1] names, or None after printing usage."""
    if len(argv) < 2 or argv[1] not in TARGETS:
        print(f'usage: {argv[0]} <{"|".join(sorted(TARGETS))}> [libfuzzer args]')
        return None
    return TARGETS[argv[1]]
