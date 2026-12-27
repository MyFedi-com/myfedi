"""A pooled connection the server dropped is replaced on checkout, instead of failing a Celery task with "server closed
the connection unexpectedly".
"""
from app import db


def test_the_engine_pings_a_pooled_connection_before_handing_it_out(app):
    with app.app_context():
        assert db.engine.pool._pre_ping is True
