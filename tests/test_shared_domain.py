"""Blocking and unblocking a domain for one user: `block_domain` and `unblock_domain` in app/shared/domain.py, through
both the API and the web branch.
"""
from types import SimpleNamespace

import pytest

from app import db
from app.constants import SRC_API, SRC_WEB
from app.models import Domain, DomainBlock
from app.shared.domain import block_domain, unblock_domain
from tests.factories import bearer, make_instance, make_user, web_ctx


def _seed_blocker():
    """A local user who is not id 1, and a Domain row to block. The first user of a test always gets id 1, which
    `User.is_admin()` treats as an admin, so that id goes to a throwaway user.
    """
    instance = make_instance('remote.example')
    burn = make_user(instance, 'burn-the-id-1-seat', local=True)
    assert burn.id == 1, 'the id-1 admin trap moved; re-derive before trusting this'

    blocker = make_user(instance, 'blocker', local=True)
    domain = Domain(name='spam.example', banned=False)
    db.session.add(domain)
    db.session.commit()
    return SimpleNamespace(blocker=blocker, domain=domain)


def test_block_domain_api_creates_the_block_and_returns_the_blocker(app, db_session):
    s = _seed_blocker()

    returned = block_domain('spam.example', SRC_API, bearer(s.blocker))

    assert returned == s.blocker.id
    assert db.session.query(DomainBlock).filter_by(
        domain_id=s.domain.id, user_id=s.blocker.id).count() == 1


def test_block_domain_web_creates_the_block_and_returns_none(app, db_session):
    """The web branch leaves the flash message to its caller. The row is asserted too, because a function that did
    nothing would also return None.
    """
    s = _seed_blocker()

    with web_ctx(app, s.blocker):
        returned = block_domain('spam.example', SRC_WEB)

    assert returned is None
    assert db.session.query(DomainBlock).filter_by(
        domain_id=s.domain.id, user_id=s.blocker.id).count() == 1


def test_block_domain_is_idempotent(app, db_session):
    s = _seed_blocker()
    block_domain('spam.example', SRC_API, bearer(s.blocker))

    returned = block_domain('spam.example', SRC_API, bearer(s.blocker))

    assert returned == s.blocker.id
    assert db.session.query(DomainBlock).count() == 1


def test_block_domain_refuses_an_unknown_domain(app, db_session):
    """Otherwise a typo would look the same as a successful block."""
    s = _seed_blocker()

    with pytest.raises(Exception, match='domain_not_found'):
        block_domain('nosuch.example', SRC_API, bearer(s.blocker))

    assert db.session.query(DomainBlock).count() == 0


def test_block_domain_refuses_this_instances_own_domain(app, db_session):
    """Blocking the instance's own domain would hide every local link post from the caller."""
    s = _seed_blocker()
    own = Domain(name=app.config['SERVER_NAME'], banned=False)
    db.session.add(own)
    db.session.commit()

    with pytest.raises(Exception, match='cannot_block_own_domain'):
        block_domain(own.name, SRC_API, bearer(s.blocker))

    with web_ctx(app, s.blocker):
        block_domain(own.name, SRC_WEB)

    assert db.session.query(DomainBlock).count() == 0


def test_block_domain_blocks_only_for_the_calling_user(app, db_session):
    """Another user's block of the same domain exists first, so a lookup by domain alone would find it and wrongly skip
    the new block.
    """
    s = _seed_blocker()
    bystander = make_user(make_instance('other.example'), 'bystander', local=True)
    db.session.add(DomainBlock(domain_id=s.domain.id, user_id=bystander.id))
    db.session.commit()

    block_domain('spam.example', SRC_API, bearer(s.blocker))
    db.session.expire_all()

    owners = {b.user_id for b in db.session.query(DomainBlock).all()}
    assert owners == {s.blocker.id, bystander.id}


def test_unblock_domain_api_removes_the_block(app, db_session):
    s = _seed_blocker()
    db.session.add(DomainBlock(domain_id=s.domain.id, user_id=s.blocker.id))
    db.session.commit()

    returned = unblock_domain('spam.example', SRC_API, bearer(s.blocker))

    assert returned == s.blocker.id
    assert db.session.query(DomainBlock).count() == 0


def test_unblock_domain_web_removes_the_block_and_returns_none(app, db_session):
    s = _seed_blocker()
    db.session.add(DomainBlock(domain_id=s.domain.id, user_id=s.blocker.id))
    db.session.commit()

    with web_ctx(app, s.blocker):
        returned = unblock_domain('spam.example', SRC_WEB)

    assert returned is None
    assert db.session.query(DomainBlock).count() == 0


def test_unblock_domain_leaves_another_users_block_alone(app, db_session):
    """The bystander's row is inserted first on purpose: a lookup by domain alone would find and delete that one."""
    s = _seed_blocker()
    bystander = make_user(make_instance('other.example'), 'bystander', local=True)
    db.session.add(DomainBlock(domain_id=s.domain.id, user_id=bystander.id))
    db.session.add(DomainBlock(domain_id=s.domain.id, user_id=s.blocker.id))
    db.session.commit()

    unblock_domain('spam.example', SRC_API, bearer(s.blocker))
    db.session.expire_all()

    owners = {b.user_id for b in db.session.query(DomainBlock).all()}
    assert owners == {bystander.id}


def test_unblock_domain_is_idempotent(app, db_session):
    s = _seed_blocker()

    returned = unblock_domain('spam.example', SRC_API, bearer(s.blocker))

    assert returned == s.blocker.id
    assert db.session.query(DomainBlock).count() == 0


def test_unblock_domain_refuses_an_unknown_domain(app, db_session):
    s = _seed_blocker()

    with pytest.raises(Exception, match='domain_not_found'):
        unblock_domain('nosuch.example', SRC_API, bearer(s.blocker))

    assert db.session.query(DomainBlock).count() == 0


def test_block_domain_web_answers_404_for_an_unknown_domain(app, db_session):
    from werkzeug.exceptions import HTTPException
    s = _seed_blocker()

    with web_ctx(app, s.blocker):
        with pytest.raises(HTTPException) as exc:
            block_domain('nosuch.example', SRC_WEB)

    assert exc.value.code == 404
    assert db.session.query(DomainBlock).count() == 0


def test_unblock_domain_web_answers_404_for_an_unknown_domain(app, db_session):
    """An existing block on a different domain is left alone."""
    from werkzeug.exceptions import HTTPException
    s = _seed_blocker()
    db.session.add(DomainBlock(domain_id=s.domain.id, user_id=s.blocker.id))
    db.session.commit()

    with web_ctx(app, s.blocker):
        with pytest.raises(HTTPException) as exc:
            unblock_domain('nosuch.example', SRC_WEB)

    assert exc.value.code == 404
    assert db.session.query(DomainBlock).count() == 1


@pytest.mark.parametrize('spelling', ['[0:0::1]', '0:0:0:0:0:0:0:1', '[::1]'])
def test_an_ipv6_domain_is_found_by_any_spelling(app, db_session, spelling):
    """Domain names are stored in `canonical_host`'s spelling, and a browser reads every spelling of an IPv6 literal as
    one address.
    """
    s = _seed_blocker()
    domain = Domain(name='::1')
    db.session.add(domain)
    db.session.commit()

    block_domain(spelling, SRC_API, bearer(s.blocker))
    assert db.session.query(DomainBlock).filter_by(domain_id=domain.id, user_id=s.blocker.id).count() == 1

    unblock_domain(spelling, SRC_API, bearer(s.blocker))
    assert db.session.query(DomainBlock).filter_by(domain_id=domain.id, user_id=s.blocker.id).count() == 0
