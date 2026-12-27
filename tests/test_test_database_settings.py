"""The disposable test database is tuned for a suite of tiny tables that are never analysed.

JIT is off (compose.test.yaml): without statistics the planner costs a post query with many joins so high that Postgres
spends seconds compiling a query that runs in milliseconds. Production tables are analysed, so this is a setting of the
test stack and not of the app.
"""
from sqlalchemy import text

from app import db


def test_the_test_database_does_not_jit_compile_queries(app, db_session):
    assert db.session.execute(text('SHOW jit')).scalar() == 'off'
