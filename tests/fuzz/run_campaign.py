"""Runs one fuzz target under atheris, on demand. Never collected by the test suite.

    python -m tests.fuzz.run_campaign is_valid_xml_utf8 -max_total_time=60

Run it with -m from the repository root; run by path, `tests` cannot be imported. The targets are
tests.fuzz.targets.REGISTRY, reached through tests.fuzz.campaign, which holds the target's lookup, the libFuzzer
arguments and the test app. Collected tests check that module, never this one, because atheris's tracing would clash
with coverage.py's.

An input that breaks a property is written to tests/fuzz/corpus/<target>/, where the corpus replay test picks it up.
"""

import os
import sys

import atheris

# The imports must happen inside instrument_imports(): atheris rewrites bytecode as a module loads, and without it
# libFuzzer gets no coverage feedback and degenerates into random bytes.
#
# Only the app, these harnesses and PIL are instrumented, so the budget is not spent on third-party branches. PIL is in
# because the image targets drive its format parsers, most of which are Python; images.py calls Image.init() at import
# so that the plugins load, and are instrumented, here.
INSTRUMENTED = ['app', 'tests', 'PIL']

with atheris.instrument_imports(include=INSTRUMENTED):
    from tests.fuzz.campaign import (TARGETS, WORK_ROOT, build_test_app,
                                     campaign_argv, select_target)


def main(argv=None):
    """Run the target argv names. Returns 2 on a usage error; otherwise libFuzzer exits the process itself."""
    argv = sys.argv if argv is None else argv
    target = select_target(argv)
    if target is None:
        return 2

    os.makedirs(os.path.join(WORK_ROOT, target.name), exist_ok=True)
    atheris.Setup(campaign_argv(argv[0], target, argv[2:]), target.check)

    if not target.needs_app:
        atheris.Fuzz()
        return 0

    with atheris.instrument_imports(include=INSTRUMENTED):
        application = build_test_app()
    # Never popped: atheris.Fuzz() exits the process when libFuzzer finishes.
    with application.app_context():
        atheris.Fuzz()
    return 0


if __name__ == '__main__':
    sys.exit(main())
