"""What `update_post_from_activity` stores when a peer's Update removes a post's url: None, as for a post that never had
one. A stored `''` would differ from the None that the next Update works out, and would run the url-change arm again.
"""

import pytest

from app import db
from app.constants import POST_TYPE_ARTICLE, POST_TYPE_LINK
from app.activitypub.util import update_post_from_activity
from app.models import File, Post
from tests.factories import make_community, make_instance, make_post, make_user

pytestmark = pytest.mark.usefixtures('site')

AP_ID = 'https://urlclear.example/notes/1'


def _update(post, activity_id, name='a post'):
    update_post_from_activity(post, {
        'id': activity_id,
        'object': {
            'id': post.ap_id,
            'type': 'Note',
            'name': name,
            'content': '<p>body</p>',
            'mediaType': 'text/html',
        },
    })


@pytest.fixture
def linked_post(db_session):
    """A remote POST_TYPE_LINK post carrying a url, ready to receive an Update."""
    make_instance('test.piefed.local', software='piefed')
    author = make_user(make_instance('urlclear.example'), 'urlclearauthor')
    community = make_community('urlclearfed')
    post = make_post(community, author, AP_ID, title='a post')
    post.url = 'https://urlclear.example/an-article'
    post.type = POST_TYPE_LINK
    db.session.commit()
    return post


def test_an_update_that_removes_the_url_stores_none(app, db_session, linked_post):
    """Compared with a post that never had a url, rather than with a literal."""
    never_had_one = make_post(linked_post.community, linked_post.author,
                              'https://urlclear.example/notes/2', title='no url here')
    assert never_had_one.url is None

    _update(linked_post, 'https://urlclear.example/activities/1')

    stored = db.session.query(Post).filter_by(ap_id=AP_ID).one()
    assert stored.url is never_had_one.url
    assert stored.type == POST_TYPE_ARTICLE


def test_a_repeated_url_removing_update_does_not_re_enter_the_branch(
        app, db_session, linked_post):
    """The url-change arm clears the post's image and deletes its File row. The post gets an image between the two
    Updates, so running the arm a second time would show.
    """
    _update(linked_post, 'https://urlclear.example/activities/1')
    assert db.session.query(Post).filter_by(ap_id=AP_ID).one().url is None

    image = File(source_url='https://urlclear.example/pic.png', file_name='pic.png')
    db.session.add(image)
    db.session.commit()
    image_id = image.id
    post = db.session.query(Post).filter_by(ap_id=AP_ID).one()
    post.image_id = image_id
    db.session.commit()

    _update(linked_post, 'https://urlclear.example/activities/2')

    stored = db.session.query(Post).filter_by(ap_id=AP_ID).one()
    assert stored.image_id == image_id
    assert db.session.query(File).filter_by(id=image_id).count() == 1
