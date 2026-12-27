"""Fixtures from tests/test_admin_reports.py that other test modules request (registered in tests/conftest.py)."""
import pytest
from flask import g

from app import db
from app.models import Site
from tests.factories import make_instance, make_user


@pytest.fixture
def admin_client(app, db_session):
    """The founder logged in, with the local instance and a remote one, for reports from each."""
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.commit()
    local = make_instance('test.piefed.local')
    admin = make_user(local, 'theadmin', local=True)
    assert admin.id == 1  # user 1 passes every permission check
    remote = make_instance('peer.example')
    db.session.commit()
    g.admin_ids = [admin.id]
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['_user_id'] = str(admin.id)
        sess['_fresh'] = True
    return client, local, remote
