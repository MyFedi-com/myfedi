"""Microblog posts are listed on their community's page and in its RSS feed. `Post.private` marks a microblog (see
tests/test_post_private_is_only_the_microblog_marker.py), so filtering on it in either place hides them from the
community they belong to.
"""

import pytest

from app import db
from tests.factories import make_community, make_instance, make_post, make_user

pytestmark = pytest.mark.usefixtures('site')


@pytest.fixture
def community_with_a_microblog(db_session):
    """A community holding one microblog post and one ordinary post, and a local viewer. The instance is public because
    a private one refuses RSS without a member's token, logged in or not.
    """
    make_instance('test.piefed.local', software='piefed')
    author = make_user(make_instance('m.example'), 'noteauthor')
    viewer = make_user(None, 'browsingviewer', local=True)
    community = make_community('notes')
    microblog = make_post(community, author, 'https://m.example/notes/1', microblog=True)
    ordinary = make_post(community, author, 'https://m.example/notes/2', title='an ordinary post')
    from app.models import Site
    db.session.get(Site, 1).private_instance = False
    db.session.commit()
    return viewer, community, microblog, ordinary


def logged_in_client(app, user):
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True
    return client


def test_microblog_post_is_listed_when_browsing_its_community(app, community_with_a_microblog):
    viewer, community, microblog, ordinary = community_with_a_microblog

    body = logged_in_client(app, viewer).get(f'/c/{community.name}').get_data(as_text=True)

    assert f'/post/{ordinary.id}' in body, 'the ordinary post should be listed'
    assert f'/post/{microblog.id}' in body


def test_microblog_post_is_in_the_community_rss_feed(app, community_with_a_microblog):
    viewer, community, microblog, ordinary = community_with_a_microblog

    body = logged_in_client(app, viewer).get(f'/community/{community.name}/feed').get_data(as_text=True)

    assert f'/post/{ordinary.id}' in body, 'the ordinary post should be in the feed'
    assert f'/post/{microblog.id}' in body
