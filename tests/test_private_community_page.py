"""A private community's HTML page is for its members only.

`Community.private` is real access control, unlike `Post.private`, which marks a microblog
(tests/test_post_private_is_only_the_microblog_marker.py). The refusal is a 403; 404 is for a banned community, or a
local-only one that the reader is signed out of. The viewer in these tests is always signed in.
"""

import pytest

from app import db
from tests.factories import make_community, make_community_member, make_instance, make_post, make_user

pytestmark = pytest.mark.usefixtures('site')


def logged_in_client(app, user):
    """A client signed in as `user`."""
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True
    return client


@pytest.fixture
def private_community(db_session):
    """A private community holding one post, and a viewer who is not a member. A test that needs a member adds the
    membership.
    """
    make_instance('test.piefed.local', software='piefed')
    author = make_user(make_instance('privpage.example'), 'privpageauthor')
    viewer = make_user(None, 'privpageviewer', local=True)
    community = make_community('privpagecomm')
    community.private = True
    db.session.commit()
    post = make_post(community, author, 'https://privpage.example/notes/1', title='a secret post')
    return viewer, community, post


def test_a_non_member_is_refused_a_private_communitys_page(app, private_community):
    viewer, community, post = private_community

    response = logged_in_client(app, viewer).get(f'/c/{community.name}')

    assert response.status_code == 403
    assert f'/post/{post.id}' not in response.get_data(as_text=True)


def test_a_member_sees_a_private_communitys_page(app, private_community):
    """The control: refusing everyone would pass the test above."""
    viewer, community, post = private_community
    make_community_member(viewer, community)

    response = logged_in_client(app, viewer).get(f'/c/{community.name}')

    assert response.status_code == 200
    assert f'/post/{post.id}' in response.get_data(as_text=True)


def test_a_moderator_of_a_private_community_sees_it(app, private_community):
    """Membership is read without regard to role, so a moderator can't be locked out."""
    viewer, community, post = private_community
    make_community_member(viewer, community, is_moderator=True)

    response = logged_in_client(app, viewer).get(f'/c/{community.name}')

    assert response.status_code == 200
    assert f'/post/{post.id}' in response.get_data(as_text=True)


def test_a_non_private_community_is_unaffected(app, db_session, site):
    """The control: the same route and a viewer who is no member, with `private` left at its default."""
    make_instance('test.piefed.local', software='piefed')
    author = make_user(make_instance('pubpage.example'), 'pubpageauthor')
    viewer = make_user(None, 'pubpageviewer', local=True)
    community = make_community('pubpagecomm')
    post = make_post(community, author, 'https://pubpage.example/notes/1', title='an open post')

    response = logged_in_client(app, viewer).get(f'/c/{community.name}')

    assert response.status_code == 200
    assert f'/post/{post.id}' in response.get_data(as_text=True)
