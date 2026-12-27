"""Blocking and unblocking a remote instance, through the API and web arms of `app/shared/site.py`."""
from types import SimpleNamespace

import pytest
from flask import get_flashed_messages

from app import db
from app.constants import SRC_API, SRC_WEB
from app.models import Instance, InstanceBlock
from app.shared.site import block_remote_instance, unblock_remote_instance
from tests.factories import bearer, make_instance, make_user, web_ctx


def _seed_blocker():
    """A local user, their own instance and a remote one.

    The blocker isn't user 1, who is always an admin.
    """
    local = make_instance('test.piefed.local', software='piefed')
    assert local.id == 1, 'instance id 1 is the local instance; re-derive if this moved'

    burn = make_user(local, 'burn-the-id-1-seat', local=True)
    assert burn.id == 1, 'the id-1 admin trap moved; re-derive before trusting this'

    blocker = make_user(local, 'blocker', local=True)
    remote = make_instance('peer.example')
    db.session.commit()
    return SimpleNamespace(blocker=blocker, local=local, remote=remote)


def test_block_remote_instance_api_creates_the_block_and_returns_the_blocker(app, db_session):
    s = _seed_blocker()

    returned = block_remote_instance(s.remote.id, SRC_API, bearer(s.blocker))

    assert returned == s.blocker.id
    assert db.session.query(InstanceBlock).filter_by(
        user_id=s.blocker.id, instance_id=s.remote.id).count() == 1


def test_block_remote_instance_web_creates_the_block_and_returns_none(app, db_session):
    """Nothing is flashed here; the caller does that. The row is checked because doing nothing would also return None.
    """
    s = _seed_blocker()

    with web_ctx(app, s.blocker):
        returned = block_remote_instance(s.remote.id, SRC_WEB)

    assert returned is None
    assert db.session.query(InstanceBlock).filter_by(
        user_id=s.blocker.id, instance_id=s.remote.id).count() == 1


def test_block_remote_instance_is_idempotent(app, db_session):
    s = _seed_blocker()
    block_remote_instance(s.remote.id, SRC_API, bearer(s.blocker))

    returned = block_remote_instance(s.remote.id, SRC_API, bearer(s.blocker))

    assert returned == s.blocker.id
    assert db.session.query(InstanceBlock).count() == 1


def test_block_remote_instance_api_refuses_the_local_instance(app, db_session):
    """The row count shows that the refusal came before the insert."""
    s = _seed_blocker()

    with pytest.raises(Exception, match='cannot block the local instance'):
        block_remote_instance(1, SRC_API, bearer(s.blocker))

    assert db.session.query(InstanceBlock).count() == 0


def test_block_remote_instance_web_refuses_the_local_instance(app, db_session):
    """The message alone isn't enough: the block must not be stored either."""
    s = _seed_blocker()

    with web_ctx(app, s.blocker):
        block_remote_instance(1, SRC_WEB)
        flashed = get_flashed_messages()

    assert flashed == ['You cannot block the local instance.']
    assert db.session.query(InstanceBlock).filter_by(
        user_id=s.blocker.id, instance_id=1).count() == 0


def test_unblock_remote_instance_api_removes_the_block(app, db_session):
    s = _seed_blocker()
    db.session.add(InstanceBlock(user_id=s.blocker.id, instance_id=s.remote.id))
    db.session.commit()

    returned = unblock_remote_instance(s.remote.id, SRC_API, bearer(s.blocker))

    assert returned == s.blocker.id
    assert db.session.query(InstanceBlock).count() == 0


def test_unblock_remote_instance_web_removes_the_block_and_returns_none(app, db_session):
    s = _seed_blocker()
    db.session.add(InstanceBlock(user_id=s.blocker.id, instance_id=s.remote.id))
    db.session.commit()

    with web_ctx(app, s.blocker):
        returned = unblock_remote_instance(s.remote.id, SRC_WEB)

    assert returned is None
    assert db.session.query(InstanceBlock).count() == 0


def test_unblock_remote_instance_leaves_another_users_block_alone(app, db_session):
    """The bystander's block is added first, so a lookup by instance alone would most likely find and delete that one.
    """
    s = _seed_blocker()
    bystander = make_user(s.local, 'bystander', local=True)
    db.session.add(InstanceBlock(user_id=bystander.id, instance_id=s.remote.id))
    db.session.add(InstanceBlock(user_id=s.blocker.id, instance_id=s.remote.id))
    db.session.commit()

    unblock_remote_instance(s.remote.id, SRC_API, bearer(s.blocker))
    db.session.expire_all()

    owners = {b.user_id for b in db.session.query(InstanceBlock).all()}
    assert owners == {bystander.id}


def test_unblock_remote_instance_is_idempotent(app, db_session):
    s = _seed_blocker()

    returned = unblock_remote_instance(s.remote.id, SRC_API, bearer(s.blocker))

    assert returned == s.blocker.id
    assert db.session.query(InstanceBlock).count() == 0
