"""Every external-facing route, one target per family (see tests/fuzz/routes.py).

The targets need the app and the test database. Their corpora are replayed by tests/test_fuzz_routes_corpus.py, which
seeds the world once per test.
"""
from tests.fuzz import routes
from tests.fuzz.targets._target import Target, hold_to_budget


def _target(family: str) -> Target:
    """The target for one family, holding each request to the routes' time budget as well as to routes.check."""
    def check(data: bytes) -> None:
        label, elapsed_ms = routes.check(family, data)
        if elapsed_ms > routes.REQUEST_BUDGET_MS:
            # Timed again and the faster kept: this is wall-clock time, since queries run in Postgres, and one stall on
            # a loaded machine is not a slow route.
            _label, again_ms = routes.check(family, data)
            elapsed_ms = min(elapsed_ms, again_ms)
        if elapsed_ms > routes.REQUEST_BUDGET_MS:
            hold_to_budget(label, elapsed_ms, routes.REQUEST_BUDGET_MS)
    check.__name__ = f'check_routes_{family}'
    return Target(name=f'routes_{family}', check=check, surface='routes', budget_ms=None, needs_app=True,
                  own_replay=True)


TARGETS = [_target(family) for family in sorted(routes.FAMILIES)]
