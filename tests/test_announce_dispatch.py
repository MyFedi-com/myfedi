"""process_announce_of_uri, which handles an Announce of a URI from a community or from a followed account, and
undo_boost.

Each activity must be logged exactly once, so most tests count the calls to log_incoming_ap."""

import pytest

from app.constants import APLOG_ANNOUNCE, APLOG_DUPLICATE, APLOG_FAILURE, APLOG_IGNORED, APLOG_SUCCESS
from tests.factories import make_community, make_follow, make_instance, make_post, make_user


@pytest.fixture
def followed_booster(db_session):
    """A remote account that a local user follows: only such an account's boosts are recorded."""
    instance = make_instance('m.example')
    booster = make_user(instance, 'booster')
    local = make_user(None, 'localuser', local=True)
    make_follow(local, booster)
    return booster


@pytest.fixture
def log_spy(monkeypatch):
    """The (type, result, message) of each log_incoming_ap call. The real one writes nothing under test, because
    LOG_ACTIVITYPUB_TO_DB is off by default."""
    calls = []

    def fake_log(id, aplog_type, aplog_result, saved_json, message=None, session=None):
        calls.append((aplog_type, aplog_result, message))

    monkeypatch.setattr('app.activitypub.util.log_incoming_ap', fake_log)
    return calls


def announce(actor_uri, object_uri):
    return {
        'id': f'{actor_uri}/statuses/1/activity',
        'type': 'Announce',
        'actor': actor_uri,
        'object': object_uri,
    }


def make_owned_community(name):
    """make_community() sets user_id=1 and instance_id=1, and both rows must exist."""
    make_user(make_instance('owner.example'), 'community_owner')
    return make_community(name)


def test_local_post_boost_is_recorded(db_session, followed_booster, monkeypatch):
    from app.activitypub.util import process_announce_of_uri
    from app.models import PostBoost
    monkeypatch.setattr('app.activitypub.util.remote_object_to_json',
                        lambda uri: pytest.fail('must not fetch local content'))
    author = make_user(None, 'localauthor', local=True)
    post = make_post(make_community('news'), author, 'https://test.piefed.local/c/news/p/1/hello')

    result = process_announce_of_uri(announce(followed_booster.ap_public_url, post.ap_id),
                                     None, 'd1', False)

    assert result is not None and result.id == post.id
    assert PostBoost.query.filter_by(post_id=post.id, user_id=followed_booster.id).count() == 1


def test_community_announce_of_local_content_is_ignored(db_session, monkeypatch, log_spy):
    from app.activitypub.util import process_announce_of_uri
    monkeypatch.setattr('app.activitypub.util.resolve_remote_post',
                        lambda *args, **kwargs: pytest.fail('must not resolve local content'))
    community = make_owned_community('news')

    result = process_announce_of_uri(
        announce('https://m.example/users/booster', 'https://test.piefed.local/c/news/p/1/hello'),
        community, 'd2', False)

    assert result is None
    assert len(log_spy) == 1
    aplog_type, aplog_result, message = log_spy[0]
    assert (aplog_type, aplog_result) == (APLOG_DUPLICATE, APLOG_IGNORED)
    assert message == 'Activity about local content which is already present'


def test_community_announce_of_remote_content_resolves(db_session, monkeypatch, log_spy):
    from app.activitypub.util import process_announce_of_uri
    seen = []
    monkeypatch.setattr('app.activitypub.util.resolve_remote_post',
                        lambda uri, community, announce_id, store: seen.append(uri) or 'resolved')
    community = make_owned_community('news')

    result = process_announce_of_uri(
        announce('https://m.example/users/booster', 'https://other.example/notes/3'),
        community, 'd3', False)

    assert result == 'resolved'
    assert seen == ['https://other.example/notes/3']
    assert len(log_spy) == 1
    aplog_type, aplog_result, message = log_spy[0]
    assert (aplog_type, aplog_result) == (APLOG_ANNOUNCE, APLOG_SUCCESS)
    assert message is None


def test_community_announce_resolution_failure_logs_once(db_session, monkeypatch, log_spy):
    from app.activitypub.util import process_announce_of_uri
    monkeypatch.setattr('app.activitypub.util.resolve_remote_post',
                        lambda *args, **kwargs: None)
    community = make_owned_community('news')

    result = process_announce_of_uri(
        announce('https://m.example/users/booster', 'https://other.example/notes/9'),
        community, 'd6', False)

    assert result is None
    assert len(log_spy) == 1
    aplog_type, aplog_result, message = log_spy[0]
    assert (aplog_type, aplog_result) == (APLOG_ANNOUNCE, APLOG_FAILURE)
    assert message == 'Could not resolve post'


def test_community_announce_without_object_uri_logs_once(db_session, monkeypatch, log_spy):
    """An empty object is refused with its own reason, instead of being looked up."""
    from app.activitypub.util import process_announce_of_uri
    monkeypatch.setattr('app.activitypub.util.resolve_remote_post',
                        lambda *args, **kwargs: pytest.fail('must not resolve a missing URI'))
    community = make_owned_community('news')

    result = process_announce_of_uri(
        announce('https://m.example/users/booster', ''), community, 'd7', False)

    assert result is None
    assert len(log_spy) == 1
    aplog_type, aplog_result, message = log_spy[0]
    assert (aplog_type, aplog_result) == (APLOG_ANNOUNCE, APLOG_FAILURE)
    assert message == 'Announce has no object URI'


def test_microblog_path_does_not_double_log_on_rejection(db_session, followed_booster, log_spy):
    """process_microblog_announce logs the reason itself, so its caller must not add a second, generic row."""
    from app.activitypub.util import process_announce_of_uri
    stranger = make_user(make_instance('stranger.example'), 'stranger')

    result = process_announce_of_uri(
        announce(stranger.ap_public_url, 'https://other.example/notes/1'), None, 'd4', False)

    assert result is None
    assert len(log_spy) == 1
    assert log_spy[0][2] == 'Announce from unfollowed actor'


def test_microblog_path_logs_a_boost_of_a_held_post_once(db_session, followed_booster, log_spy):
    """The post is already here, so nothing is fetched, but the boost must still appear in the incoming log, once."""
    from app.activitypub.util import process_announce_of_uri
    author = make_user(None, 'localauthor2', local=True)
    post = make_post(make_community('news2'), author, 'https://test.piefed.local/c/news2/p/2/hello')

    result = process_announce_of_uri(announce(followed_booster.ap_public_url, post.ap_id),
                                     None, 'd5', False)

    assert result is not None
    assert log_spy == [
        (APLOG_ANNOUNCE, APLOG_SUCCESS, None)]


def test_undo_boost_removes_the_row(db_session, followed_booster):
    from app.activitypub.util import undo_boost
    from app.activitypub.objects import record_boost
    from app.models import PostBoost
    author = make_user(make_instance('other.example'), 'bob')
    post = make_post(make_community(), author, 'https://other.example/notes/7')
    record_boost(post, followed_booster)

    result = undo_boost(post.ap_id, followed_booster)

    assert result is not None and result.id == post.id
    assert PostBoost.query.filter_by(post_id=post.id).count() == 0
    assert post.post_boosts == []


def test_undo_boost_for_unknown_post_returns_none(db_session, followed_booster):
    from app.activitypub.util import undo_boost

    assert undo_boost('https://other.example/notes/404', followed_booster) is None


def test_undo_boost_twice_is_a_no_op(db_session, followed_booster):
    """Remote instances send activities again."""
    from app.activitypub.util import undo_boost
    from app.activitypub.objects import record_boost
    author = make_user(make_instance('other.example'), 'bob')
    post = make_post(make_community(), author, 'https://other.example/notes/7')
    record_boost(post, followed_booster)

    undo_boost(post.ap_id, followed_booster)
    assert undo_boost(post.ap_id, followed_booster) is not None


def test_undo_boost_only_removes_the_undoing_users_boost(db_session, followed_booster):
    from app.activitypub.util import undo_boost
    from app.activitypub.objects import record_boost
    from app.models import PostBoost
    author = make_user(make_instance('other.example'), 'bob')
    other = make_user(make_instance('third.example'), 'carol')
    post = make_post(make_community(), author, 'https://other.example/notes/7')
    record_boost(post, followed_booster)
    record_boost(post, other)

    undo_boost(post.ap_id, followed_booster)

    assert PostBoost.query.filter_by(post_id=post.id).count() == 1
    assert PostBoost.query.filter_by(post_id=post.id, user_id=other.id).count() == 1


def test_undo_boost_does_not_log(db_session, followed_booster, log_spy):
    """The Undo branch of the inbox route logs this activity, so undo_boost must not."""
    from app.activitypub.util import undo_boost
    from app.activitypub.objects import record_boost
    author = make_user(make_instance('other.example'), 'bob')
    post = make_post(make_community(), author, 'https://other.example/notes/7')
    record_boost(post, followed_booster)

    undo_boost(post.ap_id, followed_booster)
    undo_boost('https://other.example/notes/404', followed_booster)

    assert log_spy == []
