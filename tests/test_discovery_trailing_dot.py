"""Discovery reads a host with a trailing dot as the same host, so a Domain ban or an isolated entry holds for it."""
import pytest

from app import cache, db
from app.discovery.filters import banned_domain_names, host_is_excluded
from tests.factories import make_domain


@pytest.fixture(autouse=True)
def no_memoized_answers():
    cache.clear()
    yield
    cache.clear()


def test_a_banned_or_isolated_host_is_excluded_in_its_dotted_spelling(app, db_session):
    make_domain('banned.example').banned = True
    db.session.commit()

    assert host_is_excluded('banned.example.', frozenset())
    assert host_is_excluded('banned.example.', frozenset(), banned_domain_names())
    assert host_is_excluded('isolated.example.', frozenset({'isolated.example'}))
    assert not host_is_excluded('ordinary.example.', frozenset())
