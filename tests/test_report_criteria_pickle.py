"""The deleted-report filter (app.models._without_deleted_reports) must not ride along on loaded objects.

It adds `with_loader_criteria(Report, ...)` to ORM selects. Propagated to loaders (SQLAlchemy's default), the option
stays in each loaded object's state holding the Report mapper, and no loaded object can be pickled: every
`cache.memoize` that returns model objects then fails to store its result in Redis. The suite's NullCache never pickles,
so the rest of it would not notice.

pickle.loads here only reads back what the same test just pickled.
"""
import pickle

import pytest
from flask_caching import Cache
from sqlalchemy import inspect

from app import db
from app.constants import REPORT_STATE_NEW, REPORT_TYPE_USER
from app.models import Report, User, utcnow
from tests.factories import make_user, seed_community_owner


@pytest.fixture(autouse=True)
def _local_instance(db_session):
    """Instance 1, which a local user belongs to."""
    seed_community_owner()


def _report(reporter, suspect, deleted=False):
    report = Report(reasons='spam', description='', status=REPORT_STATE_NEW, type=REPORT_TYPE_USER,
                    reporter_id=reporter.id, suspect_user_id=suspect.id, source_instance_id=1, in_community_id=None)
    if deleted:
        report.deleted_at = utcnow()
    db.session.add(report)
    db.session.commit()
    return report


def test_a_loaded_object_pickles(db_session):
    user_id = make_user(None, 'pickled', local=True).id
    db.session.expire_all()
    loaded = db.session.get(User, user_id)
    assert not inspect(loaded).load_options   # the criteria is not kept on the object
    again = pickle.loads(pickle.dumps(loaded))
    assert again.user_name == 'pickled'


def test_a_list_of_loaded_objects_pickles(db_session):
    make_user(None, 'first', local=True)
    make_user(None, 'second', local=True)
    db.session.expire_all()
    users = User.query.filter(User.user_name.in_(('first', 'second'))).order_by(User.user_name).all()
    assert [u.user_name for u in pickle.loads(pickle.dumps(users))] == ['first', 'second']


def test_a_memoized_function_returning_objects_is_cached(app, db_session):
    """With a cache that pickles (SimpleCache, like Redis), the second call is a hit."""
    cache = Cache(app, config={'CACHE_TYPE': 'SimpleCache'})
    make_user(None, 'cached', local=True)
    calls = []

    @cache.memoize(timeout=60)
    def users_named(name):
        calls.append(name)
        return User.query.filter_by(user_name=name).all()

    assert [u.user_name for u in users_named('cached')] == ['cached']
    assert [u.user_name for u in users_named('cached')] == ['cached']
    assert calls == ['cached']


def test_deleted_reports_are_still_left_out(db_session):
    reporter, suspect = make_user(None, 'reporter', local=True), make_user(None, 'suspect', local=True)
    kept = _report(reporter, suspect)
    _report(reporter, suspect, deleted=True)
    db.session.expire_all()
    assert [r.id for r in Report.query.all()] == [kept.id]
    assert Report.query.count() == 1
    every = Report.query.execution_options(include_deleted_reports=True).count()
    assert every == 2
