"""`follow_user`, `unfollow_user` and `subscribe_user` in app/shared/user.py: the pending follow of a remote or manually
approving user, the counters, the tasks sent to remote targets, and the data migration that made pending follows NULL.
"""
import contextlib
import importlib.util
import pathlib
from types import SimpleNamespace

import pytest
from flask import get_flashed_messages
from sqlalchemy import text

from app import db
from app.constants import SRC_API, SRC_PLD, SRC_WEB
from app.activitypub.util import announcer_is_followed
from app.models import Notification, NotificationSubscription, User, UserFollower, UserFollowRequest
from app.shared.user import follow_user, subscribe_user, unfollow_user
from tests.factories import bearer, make_instance, make_site, make_user, web_ctx


def _seed_followers(target_local=True):
    """A local follower and a target, local or remote by `target_local`. Id 1 goes to a third user, because
    `User.is_admin()` is true for id 1 whatever its roles.
    """
    instance = make_instance('remote.example')
    burn = make_user(instance, 'burn-the-id-1-seat', local=True)
    assert burn.id == 1, 'the id-1 admin trap moved; re-derive before trusting this'

    follower = make_user(instance, 'follower', local=True)
    target = make_user(instance, 'target', local=target_local)
    return SimpleNamespace(instance=instance, follower=follower, target=target)


@contextlib.contextmanager
def _recording_task_selector():
    """Collect every (task key, kwargs) that app/shared/user.py dispatches, and run none of them. The name is replaced
    on `app.shared.user`, which imported it directly, so patching app.shared.tasks would not intercept it.
    """
    import app.shared.user as user_module
    calls = []
    original = user_module.task_selector

    def recorder(task_key, **kwargs):
        calls.append((task_key, kwargs))
        return None

    user_module.task_selector = recorder
    try:
        yield calls
    finally:
        user_module.task_selector = original


def test_follow_then_unfollow_a_manually_approving_target_leaves_counters_at_zero(app, db_session):
    """A pending follow is not counted, so removing it must not count down either.

    The unfollow runs with the target signed in and the follower in the API token, so taking the request user instead of
    the token's would leave the follower's row in place and fail. A local target dispatches no task.
    """
    s = _seed_followers(target_local=True)
    s.target.ap_manually_approves_followers = True
    db_session.commit()

    with _recording_task_selector():
        follow_user(s.target.id, SRC_API, bearer(s.follower))
    db_session.expire_all()

    follower = db_session.get(User, s.follower.id)
    target = db_session.get(User, s.target.id)
    assert follower.num_following == 0
    assert target.num_followers == 0

    notification = db_session.query(Notification).filter_by(user_id=s.target.id).one()
    assert notification.title == 'Someone wants to follow you'

    with web_ctx(app, s.target), _recording_task_selector() as calls:
        unfollow_user(s.target.id, SRC_API, bearer(s.follower))
    assert calls == []
    db_session.expire_all()

    assert db_session.query(UserFollower).filter_by(
        local_user_id=s.follower.id, remote_user_id=s.target.id).count() == 0
    follower = db_session.get(User, s.follower.id)
    target = db_session.get(User, s.target.id)
    assert follower.num_following == 0
    assert target.num_followers == 0


def test_unfollow_with_no_follow_row_leaves_counters_alone(app, db_session):
    s = _seed_followers(target_local=True)

    with web_ctx(app, s.follower), _recording_task_selector():
        unfollow_user(s.target.id, SRC_API, bearer(s.follower))
    db_session.expire_all()

    assert db_session.get(User, s.follower.id).num_following == 0
    assert db_session.get(User, s.target.id).num_followers == 0


def test_unfollow_of_an_accepted_follow_undoes_both_counters(app, db_session):
    """The positive control for the two tests above: a counted follow is counted down again."""
    s = _seed_followers(target_local=True)

    with web_ctx(app, s.follower), _recording_task_selector():
        follow_user(s.target.id, SRC_API, bearer(s.follower))
        unfollow_user(s.target.id, SRC_API, bearer(s.follower))
    db_session.expire_all()

    assert db_session.get(User, s.follower.id).num_following == 0
    assert db_session.get(User, s.target.id).num_followers == 0


def test_unfollow_user_dispatches_a_task_for_a_remote_target(app, db_session):
    s = _seed_followers(target_local=False)

    with _recording_task_selector() as follow_calls:
        follow_user(s.target.id, SRC_API, bearer(s.follower))
    assert ('follow_user', {'to_follow_id': s.target.id, 'user_id': s.follower.id}) in follow_calls

    with _recording_task_selector() as unfollow_calls:
        unfollow_user(s.target.id, SRC_API, bearer(s.follower))
    assert ('unfollow_user', {'to_follow_id': s.target.id, 'user_id': s.follower.id}) in unfollow_calls


def test_a_follow_of_a_remote_user_is_stored_pending(app, db_session):
    """Pending is None, not False, which means refused. `announcer_is_followed` lets pending follows through and shuts
    refused ones out.
    """
    s = _seed_followers(target_local=False)

    with _recording_task_selector():
        follow_user(s.target.id, SRC_API, bearer(s.follower))

    row = UserFollower.query.filter_by(local_user_id=s.follower.id, remote_user_id=s.target.id).one()
    assert row.is_accepted is None
    assert announcer_is_followed(s.target.id) is True


@pytest.mark.parametrize('is_accepted', [True, None])
def test_following_a_remote_user_already_followed_is_a_no_op(app, db_session, is_accepted):
    """Repeating a follow, accepted or pending, adds no row and sends no second Follow."""
    s = _seed_followers(target_local=False)
    db.session.add(UserFollower(local_user_id=s.follower.id, remote_user_id=s.target.id,
                                is_inward=False, is_accepted=is_accepted))
    db.session.commit()

    with _recording_task_selector() as calls:
        follow_user(s.target.id, SRC_API, bearer(s.follower))

    rows = UserFollower.query.filter_by(local_user_id=s.follower.id, remote_user_id=s.target.id).all()
    assert [row.is_accepted for row in rows] == [is_accepted]
    assert calls == []


def test_following_a_local_user_already_followed_changes_no_counts(app, db_session):
    s = _seed_followers(target_local=True)
    follow_user(s.target.id, SRC_API, bearer(s.follower))
    following, followers = s.follower.num_following, s.target.num_followers
    notifications = Notification.query.filter_by(user_id=s.target.id).count()

    follow_user(s.target.id, SRC_API, bearer(s.follower))

    assert UserFollower.query.filter_by(local_user_id=s.follower.id, remote_user_id=s.target.id).count() == 1
    assert (s.follower.num_following, s.target.num_followers) == (following, followers)
    assert Notification.query.filter_by(user_id=s.target.id).count() == notifications


def test_following_again_after_a_refusal_replaces_the_refused_row(app, db_session):
    """A refused row left beside the new one could still be the one `is_following` reads."""
    s = _seed_followers(target_local=False)
    db.session.add(UserFollower(local_user_id=s.follower.id, remote_user_id=s.target.id,
                                is_inward=False, is_accepted=False))
    db.session.commit()

    with _recording_task_selector():
        follow_user(s.target.id, SRC_API, bearer(s.follower))

    rows = UserFollower.query.filter_by(local_user_id=s.follower.id, remote_user_id=s.target.id).all()
    assert [row.is_accepted for row in rows] == [None]


def test_the_migration_turns_pending_false_rows_into_null_and_keeps_refusals(app, db_session):
    """A Reject deletes the follow request, so a False row whose request still exists was never refused and becomes
    NULL.
    """
    path = pathlib.Path(__file__).resolve().parent.parent / 'migrations' / 'versions' / \
        '23d65cdb8207_pending_follows_are_null.py'
    spec = importlib.util.spec_from_file_location('pending_follows_are_null', path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    s = _seed_followers(target_local=False)
    refuser = make_user(s.instance, 'refuser', local=False)
    db.session.add_all([
        UserFollower(local_user_id=s.follower.id, remote_user_id=s.target.id, is_inward=False, is_accepted=False),
        UserFollower(local_user_id=s.follower.id, remote_user_id=refuser.id, is_inward=False, is_accepted=False),
        UserFollowRequest(user_id=s.follower.id, follow_id=s.target.id),
    ])
    db.session.commit()

    db.session.execute(text(migration.PENDING_FOLLOWS_SQL))
    db.session.commit()

    assert s.follower.is_following(s.target) == 'pending'
    assert s.follower.is_following(refuser) == 'refused'


def test_a_third_source_reaches_the_flash_branches_the_web_arm_cannot(app, db_session):
    """Asking for the state a subscription is already in flashes a message for any source but the API. The web arm
    cannot get there, because it works out `subscribe` from the row itself, so SRC_PLD stands in as a source that is
    neither; no production caller passes it.

    The flashed text is what is asserted: the response is a 200 with or without it. The Site row is needed to render the
    toggle.
    """
    make_site()
    s = _seed_followers(target_local=True)

    with web_ctx(app, s.follower):
        result = subscribe_user(s.target.id, False, SRC_PLD)
        flashed = get_flashed_messages()

    assert result.status_code == 200
    assert flashed == ['A subscription for this user did not exist.']
    assert db_session.query(NotificationSubscription).filter_by(
        entity_id=s.target.id, user_id=s.follower.id).count() == 0

    subscribe_user(s.target.id, True, SRC_API, auth=bearer(s.follower))

    with web_ctx(app, s.follower):
        result = subscribe_user(s.target.id, True, SRC_PLD)
        flashed = get_flashed_messages()

    assert result.status_code == 200
    assert flashed == ['A subscription for this user already existed.']
    assert db_session.query(NotificationSubscription).filter_by(
        entity_id=s.target.id, user_id=s.follower.id).count() == 1


@pytest.mark.parametrize('banned', [True, None])
def test_subscribing_to_a_banned_or_missing_user_is_a_404(app, db_session, banned):
    """`banned=None` stands for an id nobody has."""
    from werkzeug.exceptions import NotFound
    s = _seed_followers()
    target_id = s.target.id
    if banned:
        s.target.banned = True
        db.session.commit()
    else:
        target_id += 1000

    with web_ctx(app, s.follower):
        with pytest.raises(NotFound):
            subscribe_user(target_id, True, SRC_WEB)
