"""The database fixture and the basic factories work: a clean database for each test, and a followed remote user."""
def test_database_is_reachable_and_empty(db_session):
    from app.models import User
    assert User.query.count() == 0


def test_factories_build_a_followed_remote_user(db_session):
    from tests.factories import make_instance, make_user, make_follow
    from app.models import UserFollower

    remote_instance = make_instance('m.example')
    alice = make_user(remote_instance, 'alice')
    local = make_user(None, 'localuser', local=True)
    make_follow(local, alice)

    assert UserFollower.query.filter_by(remote_user_id=alice.id, is_inward=False).count() == 1


def test_truncation_between_tests(db_session):
    from app.models import User
    assert User.query.count() == 0
