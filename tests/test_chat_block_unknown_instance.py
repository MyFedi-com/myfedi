"""Blocking an instance from a chat: an id with no instance is a 404, as at /instance/<id>/block, rather than a broken
foreign key and a 500.
"""
import pytest

from app import db
from app.models import InstanceBlock
from tests.factories import make_instance, make_user
from tests.test_admin_site_profile import csrf, login

pytestmark = pytest.mark.usefixtures('site')


def test_blocking_an_instance_that_does_not_exist_is_not_found(app, db_session):
    user = make_user(make_instance('test.piefed.local', software='piefed'), 'chatblocker', local=True)
    user.verified = True
    db.session.commit()
    client = app.test_client()
    login(client, user)
    token = csrf(app, client)
    assert client.post('/chat/999999/block_instance', data={'csrf_token': token}).status_code == 404


def test_blocking_an_instance_that_exists_still_blocks_it(app, db_session):
    user = make_user(make_instance('test.piefed.local', software='piefed'), 'chatblocker2', local=True)
    user.verified = True
    remote = make_instance('remote.example', software='piefed')
    db.session.commit()
    client = app.test_client()
    login(client, user)
    token = csrf(app, client)
    assert client.post(f'/chat/{remote.id}/block_instance', data={'csrf_token': token}).status_code == 302
    assert db.session.query(InstanceBlock).filter_by(user_id=user.id, instance_id=remote.id).count() == 1
