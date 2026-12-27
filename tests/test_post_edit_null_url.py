"""GET /post/<id>/edit answers 401, not 500, to someone who does not own a VIDEO post whose `url` is NULL.

post_edit chooses the form, and so calls is_video_url(post.url), before it checks who owns the post. A peer's Update
can clear the url and leave the type, so a NULL url is a normal state that the helper must accept. `urlparse(None)`
does not raise; it returns bytes parts, which fail later with a TypeError.
"""

import pytest

from app import db
from app.constants import POST_TYPE_VIDEO
from tests.factories import make_community, make_instance, make_post, make_user

pytestmark = pytest.mark.usefixtures('site')

MP4 = 'https://vid.example/clip.mp4'


@pytest.fixture
def edit_scenario(db_session):
    """An author with two VIDEO posts, one with an .mp4 url and one with NULL, and an unrelated signed-in viewer."""
    make_instance('test.piefed.local', software='piefed')
    author = make_user(None, 'editauthor', local=True)
    viewer = make_user(None, 'editviewer', local=True)
    community = make_community('editvideos')

    with_url = make_post(community, author, 'https://vid.example/edit/1',
                         title='a video with a url')
    with_url.type = POST_TYPE_VIDEO
    with_url.url = MP4

    without_url = make_post(community, author, 'https://vid.example/edit/2',
                            title='a video whose url was removed')
    without_url.type = POST_TYPE_VIDEO
    without_url.url = None

    db.session.commit()
    assert without_url.url is None
    return author, viewer, with_url, without_url


def _get_edit(app, user, post):
    """The edit page's response for a client signed in as `user`."""
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True
    return client.get(f'/post/{post.id}/edit')


class TestNonOwnerGetsUnauthorisedNotServerError:
    """The refusal must come from the ownership check, whatever state the post is in."""
    def test_a_video_post_with_no_url_refuses_a_non_owner_with_401(self, app, edit_scenario):
        _author, viewer, _with_url, without_url = edit_scenario

        response = _get_edit(app, viewer, without_url)

        assert response.status_code == 401, (
            f'expected 401 from the ownership check, got {response.status_code}'
        )

    def test_an_ordinary_video_post_still_refuses_a_non_owner_with_401(self, app, edit_scenario):
        """The control: a post with a url gets the same answer."""
        _author, viewer, with_url, _without_url = edit_scenario

        response = _get_edit(app, viewer, with_url)

        assert response.status_code == 401
