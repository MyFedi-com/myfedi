"""The feed's clause for posts boosted by followed accounts (FOLLOWED_BOOSTER_SQL in app/followed_sql.py), run as SQL by
itself. This keeps the test clear of Flask-Login and the rest of the feed query;
tests/test_subscribed_feed_microblogs.py drives the whole of get_deduped_post_ids.
"""

import re

import pytest
from sqlalchemy import text

from app import db
import app.utils as app_utils
from app.activitypub.objects import record_boost
from app.followed_sql import FOLLOWED_AUTHOR_SQL, FOLLOWED_BOOSTER_SQL, MICROBLOG_GATE
from tests.factories import make_community, make_follow, make_instance, make_post, make_user

# Wrapped so the fragment can run by itself against "post" as p.
BOOST_CLAUSE = f'''SELECT p.id FROM "post" as p WHERE
{FOLLOWED_BOOSTER_SQL}'''


@pytest.fixture
def scenario(db_session):
    """A local user follows booster. Stranger authors a post. Booster boosts it."""
    instance = make_instance('m.example')
    booster = make_user(instance, 'booster')
    stranger = make_user(make_instance('other.example'), 'stranger')
    local = make_user(None, 'localuser', local=True)
    make_follow(local, booster)
    post = make_post(make_community(), stranger, 'https://other.example/notes/1')
    record_boost(post, booster)
    return local, post, stranger


def test_boosted_post_is_visible(db_session, scenario):
    local, post, _ = scenario

    ids = [row[0] for row in db.session.execute(text(BOOST_CLAUSE), {'local_user_id': local.id, 'visibility_viewer_id': local.id})]

    assert post.id in ids


def test_unboosted_post_is_not_visible(db_session, scenario):
    local, _, stranger = scenario
    other_post = make_post(make_community('other'), stranger, 'https://other.example/notes/2')

    ids = [row[0] for row in db.session.execute(text(BOOST_CLAUSE), {'local_user_id': local.id, 'visibility_viewer_id': local.id})]

    assert other_post.id not in ids


def test_boost_by_unfollowed_account_is_not_visible(db_session, scenario):
    """Here there is a boost, unlike in the test above, so this one tests whose it is."""
    local, _, stranger = scenario
    unfollowed_booster = make_user(make_instance('unfollowed.example'), 'unfollowedbooster')
    other_post = make_post(make_community('unfollowed-booster-community'), stranger,
                            'https://other.example/notes/3')
    record_boost(other_post, unfollowed_booster)

    ids = [row[0] for row in db.session.execute(text(BOOST_CLAUSE), {'local_user_id': local.id, 'visibility_viewer_id': local.id})]

    assert other_post.id not in ids


def test_not_visible_to_a_user_who_follows_nobody(db_session, scenario):
    _, post, _ = scenario
    someone_else = make_user(None, 'someoneelse', local=True)

    ids = [row[0] for row in db.session.execute(text(BOOST_CLAUSE),
                                                {'local_user_id': someone_else.id, 'visibility_viewer_id': someone_else.id})]

    assert ids == []


def test_inward_follow_does_not_open_visibility(db_session):
    """is_inward=True means the remote account follows the local one. A row between the two is not enough: its direction
    counts.
    """
    instance = make_instance('inward.example')
    booster = make_user(instance, 'inwardbooster')
    stranger = make_user(make_instance('inward-stranger.example'), 'inwardstranger')
    local = make_user(None, 'inwardlocal', local=True)
    make_follow(local, booster, is_inward=True)  # booster follows local, not the other way round
    post = make_post(make_community('inward-test'), stranger, 'https://inward-stranger.example/notes/1')
    record_boost(post, booster)

    ids = [row[0] for row in db.session.execute(text(BOOST_CLAUSE), {'local_user_id': local.id, 'visibility_viewer_id': local.id})]

    assert post.id not in ids


def test_boosted_microblog_post_is_visible(db_session):
    """new_post sets `private` for every object without a title, so a gate on p.private would hide every boosted
    microblog post.
    """

    instance = make_instance('m.example')
    booster = make_user(instance, 'booster')
    stranger = make_user(make_instance('other.example'), 'stranger')
    local = make_user(None, 'localuser', local=True)
    make_follow(local, booster)
    post = make_post(make_community(), stranger, 'https://other.example/notes/1', microblog=True)
    record_boost(post, booster)

    ids = [row[0] for row in db.session.execute(text(BOOST_CLAUSE), {'local_user_id': local.id, 'visibility_viewer_id': local.id})]

    assert post.id in ids


def test_the_boost_disjunct_carries_no_microblog_gate():
    """The same rule on the SQL itself, for both follow sources: neither may be gated on `private`."""
    assert MICROBLOG_GATE not in FOLLOWED_BOOSTER_SQL
    assert MICROBLOG_GATE not in FOLLOWED_AUTHOR_SQL
    assert 'private' not in FOLLOWED_BOOSTER_SQL
    assert 'private' not in FOLLOWED_AUTHOR_SQL


def test_a_pending_follow_of_the_booster_does_not_surface_the_boost(db_session):
    """Only an accepted follow counts, as in the viewer predicate."""
    booster = make_user(make_instance('pending.example'), 'pendingbooster')
    author = make_user(make_instance('pending-author.example'), 'pendingauthor')
    local = make_user(None, 'pendinglocal', local=True)
    make_follow(local, booster, is_accepted=None)
    post = make_post(make_community('pending-test'), author, 'https://pending-author.example/notes/1')
    record_boost(post, booster)

    ids = [row[0] for row in db.session.execute(text(BOOST_CLAUSE), {'local_user_id': local.id, 'visibility_viewer_id': local.id})]

    assert post.id not in ids


@pytest.mark.parametrize('sql, binds', [
    ('FOLLOWED_AUTHOR_SQL', {'local_user_id', 'visibility_viewer_id'}),
    ('FOLLOWED_BOOSTER_SQL', {'local_user_id', 'visibility_viewer_id'}),
    ('FOLLOWED_AUTHOR_PUBLIC_SQL', {'local_user_id'}),
    ('FOLLOWED_BOOSTER_PUBLIC_SQL', {'local_user_id'}),
])
def test_each_follow_source_binds_what_get_deduped_post_ids_supplies(sql, binds):
    """The PUBLIC (RSS) clauses bind :local_user_id only, and get_deduped_post_ids supplies :visibility_viewer_id only
    with the other two. A mismatch would fail when the query runs.
    """
    assert set(re.findall(r':(\w+)', getattr(app_utils, sql))) == binds
