"""`record_boost` and `remove_boost`: the PostBoost row, and the `post_boosts` cache on the post."""
import pytest

from tests.factories import make_community, make_follow, make_instance, make_post, make_user


@pytest.fixture
def boosted(db_session):
    """A post, and a remote user who can boost it."""
    from app.models import User
    instance = make_instance('m.example')
    author = make_user(instance, 'author')
    booster = make_user(instance, 'booster')
    community = make_community()
    post = make_post(community, author, 'https://m.example/notes/1')
    return post, booster


def test_record_boost_creates_one_row(db_session, boosted):
    from app.activitypub.objects import record_boost
    from app.models import PostBoost
    post, booster = boosted

    record_boost(post, booster)

    assert PostBoost.query.filter_by(post_id=post.id, user_id=booster.id).count() == 1


def test_record_boost_is_idempotent(db_session, boosted):
    """Other servers deliver the same Announce again."""
    from app.activitypub.objects import record_boost
    from app.models import PostBoost
    post, booster = boosted

    record_boost(post, booster)
    record_boost(post, booster)

    assert PostBoost.query.filter_by(post_id=post.id).count() == 1


def test_record_boost_populates_cache(db_session, boosted):
    from app.activitypub.objects import record_boost
    post, booster = boosted

    record_boost(post, booster)

    assert len(post.post_boosts) == 1
    assert post.post_boosts[0]['user_id'] == booster.id
    assert post.post_boosts[0]['display_name'] == 'booster'


def test_remove_boost_deletes_the_row(db_session, boosted):
    from app.activitypub.objects import record_boost, remove_boost
    from app.models import PostBoost
    post, booster = boosted

    record_boost(post, booster)
    remove_boost(post, booster)

    assert PostBoost.query.filter_by(post_id=post.id).count() == 0
    assert post.post_boosts == []


def test_remove_boost_when_absent_is_a_no_op(db_session, boosted):
    """Other servers send the same Undo again."""
    from app.activitypub.objects import remove_boost
    from app.models import PostBoost
    post, booster = boosted

    remove_boost(post, booster)
    remove_boost(post, booster)

    assert PostBoost.query.filter_by(post_id=post.id).count() == 0
    assert not post.post_boosts


def test_two_boosters_both_recorded(db_session, boosted):
    """A repeat counts once per user, not once per post."""
    from app.activitypub.objects import record_boost
    from app.models import PostBoost
    post, booster = boosted
    other = make_user(make_instance('other.example'), 'other')

    record_boost(post, booster)
    record_boost(post, other)

    assert PostBoost.query.filter_by(post_id=post.id).count() == 2
