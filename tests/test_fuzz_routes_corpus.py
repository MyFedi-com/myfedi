"""Replays every committed route seed: the world is seeded once per test, and each input runs against it restored from
its snapshot, held to the same oracle and budget as the atheris campaign (its target's own check). All findings of a
part are listed together.
"""
from pathlib import Path

import pytest

from tests.fuzz import routes
from tests.fuzz.routes import FAMILIES
from tests.fuzz.targets import REGISTRY

CORPUS_ROOT = Path(__file__).parent / 'fuzz' / 'corpus'
KNOWN_UNFIXED: dict[str, str] = {}   # 'routes_<family>/<file>' -> the finding, until its fix
PARTS = 4  # each family's seeds in this many tests, so none nears the timeout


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
