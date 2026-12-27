"""The dillo theme's own `render_video` teaser macro must survive a video post whose url is NULL: `None.endswith`
raises, and the whole listing would answer 500, not just that teaser. Such posts exist, because clearing a post's url
does not reset its type.

The tests use `/home/<sort>/<view_filter>` because dillo's own `index.html` includes dillo's teasers. `/c/<name>` cannot
reach them: dillo has no community template, and the base one imports the base macros by a literal path.
"""

import pytest

from app import db
from app.constants import POST_TYPE_VIDEO
from tests.factories import make_community, make_instance, make_post, make_user

pytestmark = pytest.mark.usefixtures('site')

MP4 = 'https://vid.example/clip.mp4'


@pytest.fixture
def dillo_listing(db_session):
    """A viewer on the dillo theme and two video posts, one with a url and one without."""
    make_instance('test.piefed.local', software='piefed')
    author = make_user(make_instance('vid.example'), 'dillovidauthor')
    viewer = make_user(None, 'dilloviewer', local=True)
    viewer.theme = 'dillo'
    community = make_community('dillovideos')

    with_url = make_post(community, author, 'https://vid.example/notes/1',
                         title='a video with a url')
    with_url.type = POST_TYPE_VIDEO
    with_url.url = MP4

    without_url = make_post(community, author, 'https://vid.example/notes/2',
                            title='a video whose url was removed')
    without_url.type = POST_TYPE_VIDEO
    without_url.url = None

    db.session.commit()
    assert without_url.url is None
    return viewer, with_url, without_url


def _body(app, viewer):
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['_user_id'] = str(viewer.id)
        sess['_fresh'] = True
    response = client.get('/home/new/all')
    assert response.status_code == 200, f'the listing did not render: {response.status_code}'
    return response.get_data(as_text=True)


def test_the_page_really_rendered_the_dillo_theme(app, dillo_listing):
    """`themes/dillo/styles.css` comes only from dillo's base template. Without this check the other two tests could
    pass against the main theme's macro.
    """
    viewer, _with_url, _without_url = dillo_listing

    assert 'themes/dillo/styles.css' in _body(app, viewer)


def test_a_video_post_with_no_url_does_not_break_the_listing(app, dillo_listing):
    """The post with a url is asserted too, because a crash takes the whole listing down."""
    viewer, with_url, without_url = dillo_listing

    body = _body(app, viewer)

    assert f'/post/{without_url.id}' in body
    assert f'/post/{with_url.id}' in body, 'the crash takes the whole listing, not one teaser'


def test_an_ordinary_video_post_still_renders_its_player(app, dillo_listing):
    """A guard placed too wide would drop the player from every video post, and the test above would still pass."""
    viewer, _with_url, _without_url = dillo_listing

    body = _body(app, viewer)

    assert f'<source src="{MP4}" type="video/mp4" />' in body
