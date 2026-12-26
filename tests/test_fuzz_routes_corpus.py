"""Replays every committed route seed (spec 2026-11-13-fuzz-every-route-design §5, gate 2): the world is seeded once
per family, and each input runs against it restored from its snapshot, held to the same oracle and budget as the
atheris campaign (its target's own check). A part's every finding is listed together; each family's seeds are split over PARTS tests.

KNOWN_UNFIXED pins a finding queued for its tier as strictly failing, with why: one that starts to pass fails here."""
from pathlib import Path

import pytest

from tests.fuzz import routes
from tests.fuzz.routes import FAMILIES
from tests.fuzz.targets import REGISTRY

CORPUS_ROOT = Path(__file__).parent / 'fuzz' / 'corpus'
KNOWN_UNFIXED: dict[str, str] = {}   # 'routes_<family>/<file>' -> the finding, until its fix
PARTS = 4   # each family's seeds in this many tests, every PARTS-th seed in each, so none nears the timeout as the
            # corpus grows (the web family alone took 34 s of 60, and timed out in a 6-worker run)


@pytest.fixture
def world(db_session):
    """The seeded world and its snapshot for one family's replay, and their triggers taken away after it."""
    routes.prepare(force=True)
    yield
    routes.forget()


@pytest.mark.parametrize('part', range(PARTS))
@pytest.mark.parametrize('family', sorted(FAMILIES))
def test_every_route_seed_satisfies_the_oracle(world, family, part):
    failures, fixed = [], []
    for path in sorted((CORPUS_ROOT / f'routes_{family}').glob('*'))[part::PARTS]:
        case = f'routes_{family}/{path.name}'
        try:
            REGISTRY[f'routes_{family}'].check(path.read_bytes())
        except AssertionError as finding:
            if case not in KNOWN_UNFIXED:
                failures.append(f'{case}: {finding}')
        else:
            if case in KNOWN_UNFIXED:
                fixed.append(case)
    assert not fixed, f'pinned as unfixed but passing now: remove them from KNOWN_UNFIXED: {fixed}'
    assert not failures, f'{len(failures)} findings:\n' + '\n'.join(failures)
