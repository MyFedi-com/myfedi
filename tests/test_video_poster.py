"""A video's poster and its JSON-LD thumbnail name only a picture we serve ourselves (File.poster_url).

A search engine indexes a page's <video> only with a thumbnail it can fetch: the <video poster> or a VideoObject's
thumbnailUrl. A peer's address is often unreachable to it or throttled, and an empty poster is no thumbnail at all, so
both are left out.
"""
import json
import re

import pytest
from bs4 import BeautifulSoup

from app import db
from app.constants import POST_TYPE_LINK, POST_TYPE_VIDEO
from app.models import File, Language, Site
from app.storefront import storefront_url
from tests.factories import make_community, make_community_member, make_instance, make_post, make_site, make_user
from tests.test_modern_ui import configure

LOCAL_MEDIUM = 'app/static/media/posts/ab/cd/frame.webp'
LOCAL_THUMB = 'app/static/media/posts/ab/cd/frame_thumb.webp'
PEER_PICTURE = 'https://peer.example/pictrs/image/frame.jpg'
PEER_VIDEO = 'https://peer.example/videos/clip.mp4'


def a_file(**columns) -> File:
    file = File(**columns)
    db.session.add(file)
    db.session.commit()
    return file


class TestPosterUrl:
    """File.poster_url, for each place a picture may be kept."""

    def test_our_copy_is_the_poster(self, app, db_session):
        file = a_file(file_path=LOCAL_MEDIUM, source_url=PEER_PICTURE)
        with app.test_request_context():
            assert file.poster_url() == file.medium_url() == f'{storefront_url()}/static/media/posts/ab/cd/frame.webp'

    def test_canonical_and_base_reach_the_copy(self, app, db_session):
        file = a_file(file_path=LOCAL_MEDIUM)
        with app.test_request_context():
            assert file.poster_url(canonical=True) == file.medium_url(canonical=True)
            assert file.poster_url(base='https://other.example') == \
                'https://other.example/static/media/posts/ab/cd/frame.webp'

    def test_a_thumbnail_we_wrote_is_the_poster_without_a_copy(self, app, db_session):
        file = a_file(thumbnail_path=LOCAL_THUMB, thumbnail_written_by_us=True, source_url=PEER_PICTURE)
        with app.test_request_context():
            assert file.poster_url() == file.thumbnail_url()
            assert file.poster_url().endswith('/static/media/posts/ab/cd/frame_thumb.webp')

    def test_a_thumbnail_path_we_did_not_write_is_none(self, app, db_session):
        file = a_file(thumbnail_path=LOCAL_THUMB, thumbnail_written_by_us=False, source_url=PEER_PICTURE)
        with app.test_request_context():
            assert file.poster_url() == ''

    def test_a_peers_picture_is_none(self, app, db_session):
        """thumbnail_url falls back to the peer's own address; the poster must not."""
        file = a_file(source_url=PEER_PICTURE)
        with app.test_request_context():
            assert file.thumbnail_url() == PEER_PICTURE
            assert file.poster_url() == ''

    def test_nothing_is_none(self, app, db_session):
        with app.test_request_context():
            assert a_file().poster_url() == ''

    def test_an_upload_kept_only_at_our_address_is_the_poster(self, app, db_session):
        url = f"{app.config['SERVER_URL']}/static/media/posts/ab/cd/upload.jpg"
        file = a_file(source_url=url)
        with app.test_request_context():
            assert file.poster_url() == url

    @pytest.mark.parametrize('name', ['clip.mp4', 'clip.WEBM', 'clip.mov', 'clip.m4v'])
    def test_a_video_file_is_no_picture(self, app, db_session, name):
        """A Loops post's picture is the video itself; a <video> cannot show it as its poster."""
        server = app.config['SERVER_URL']
        with app.test_request_context():
            assert a_file(source_url=f'{server}/static/media/posts/ab/cd/{name}').poster_url() == ''
            assert a_file(file_path=f'app/static/media/posts/ab/cd/{name}').poster_url() == ''
            assert a_file(thumbnail_path=f'app/static/media/posts/ab/cd/{name}',
                          thumbnail_written_by_us=True).poster_url() == ''


@pytest.fixture
def world(app, db_session):
    """A community and a remote author in it, on an instance that is open to guests."""
    make_site()
    db.session.get(Site, 1).private_instance = False
    db.session.add(Language(code='und', name='Undetermined'))
    author = make_user(make_instance('peer.example'), 'alice')
    community = make_community()
    make_community_member(author, community)
    db.session.commit()
    return community, author


def a_video_post(world, picture=None, url=PEER_VIDEO, post_type=POST_TYPE_VIDEO, **columns):
    community, author = world
    post = make_post(community, author, 'https://peer.example/post/1', title='a clip')
    post.type = post_type
    post.url = url
    if picture is not None:
        post.image_id = picture.id
    for name, value in columns.items():
        setattr(post, name, value)
    db.session.commit()
    return post


def html_of(app, post, user=None) -> str:
    client = app.test_client()
    if user is not None:
        with client.session_transaction() as sess:
            sess['_user_id'] = str(user.id)
            sess['_fresh'] = True
    response = client.get(f'/post/{post.id}', follow_redirects=True)
    assert response.status_code == 200, response.status_code
    return response.get_data(as_text=True)


def posters(html) -> list:
    return [video.get('poster') for video in BeautifulSoup(html, 'html.parser').find_all('video')]


def json_ld(html) -> dict:
    blocks = re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)
    return json.loads(next(block for block in blocks if 'SocialMediaPosting' in block))


class TestVideoPoster:
    """Post.video_poster, which templates read."""

    def test_none_without_a_picture(self, app, world):
        assert a_video_post(world).video_poster() == ''

    def test_the_pictures_poster(self, app, world):
        post = a_video_post(world, a_file(file_path=LOCAL_MEDIUM))
        with app.test_request_context():
            assert post.video_poster() == post.image.poster_url() != ''


@pytest.mark.parametrize('ui', ['classic', 'modern'])
class TestPostPage:
    """The post page of both UIs, for a guest."""

    def test_a_picture_of_ours_is_the_poster_and_the_thumbnail(self, app, world, ui):
        configure(default_ui=ui)
        post = a_video_post(world, a_file(file_path=LOCAL_MEDIUM, source_url=PEER_PICTURE))

        html = html_of(app, post)

        found = [poster for poster in posters(html) if poster]
        assert found and all(poster.endswith('/static/media/posts/ab/cd/frame.webp') for poster in found)
        assert PEER_PICTURE not in str(posters(html))
        video = json_ld(html)['video']
        assert video['@type'] == 'VideoObject'
        assert video['name'] == video['description'] == 'a clip'
        assert video['thumbnailUrl'] == found[0]
        assert video['contentUrl'] == PEER_VIDEO
        assert video['uploadDate'] == post.posted_at.isoformat() + 'Z'

    def test_a_peers_picture_is_no_poster_and_no_video_object(self, app, world, ui):
        configure(default_ui=ui)
        post = a_video_post(world, a_file(source_url=PEER_PICTURE))

        html = html_of(app, post)

        assert posters(html) and not any(posters(html))
        assert 'video' not in json_ld(html)

    def test_no_picture_is_no_poster_and_no_video_object(self, app, world, ui):
        configure(default_ui=ui)
        html = html_of(app, a_video_post(world))

        assert posters(html) and not any(posters(html))
        assert 'video' not in json_ld(html)

    def test_a_link_to_a_video_file_carries_our_poster(self, app, world, ui):
        configure(default_ui=ui)
        post = a_video_post(world, a_file(file_path=LOCAL_MEDIUM), post_type=POST_TYPE_LINK)

        html = html_of(app, post)

        assert any(poster and poster.endswith('frame.webp') for poster in posters(html))
        assert json_ld(html)['video']['contentUrl'] == PEER_VIDEO

    def test_an_embed_has_no_video_object(self, app, world, ui):
        """A VideoObject is only for a video file the page plays: an embedded player names its own thumbnail."""
        configure(default_ui=ui)
        post = a_video_post(world, a_file(file_path=LOCAL_MEDIUM), url='https://vimeo.com/123')

        assert 'video' not in json_ld(html_of(app, post))

    @pytest.mark.usefixtures('nsfw_shown')
    @pytest.mark.parametrize('columns', [{'nsfw': True}, {'nsfl': True}, {'content_warning': 'look away'}])
    def test_a_warned_or_sensitive_post_has_no_video_object(self, app, world, ui, columns):
        configure(default_ui=ui)
        post = a_video_post(world, a_file(file_path=LOCAL_MEDIUM), **columns)
        shows_nsfw = make_user(make_instance('local.example'), 'carol', local=True)
        shows_nsfw.hide_nsfw = 0
        shows_nsfw.hide_nsfl = 0
        post.comments_enabled = False
        db.session.commit()

        html = html_of(app, post, shows_nsfw)

        assert any(posters(html))   # the page still plays it, with its poster
        assert 'video' not in json_ld(html)


@pytest.mark.parametrize('ui', ['classic', 'modern'])
class TestFeed:
    """The teaser of a video post in its community's feed."""

    def page(self, app, post) -> str:
        response = app.test_client().get(f'/c/{post.community.link()}', follow_redirects=True)
        assert response.status_code == 200, response.status_code
        return response.get_data(as_text=True)

    def test_a_teasers_video_carries_our_poster(self, app, world, ui):
        configure(default_ui=ui)
        post = a_video_post(world, a_file(file_path=LOCAL_MEDIUM, source_url=PEER_PICTURE))

        found = posters(self.page(app, post))

        assert any(poster and poster.endswith('/static/media/posts/ab/cd/frame.webp') for poster in found)
        assert PEER_PICTURE not in str(found)

    def test_a_teasers_video_with_a_peers_picture_has_no_poster(self, app, world, ui):
        configure(default_ui=ui)
        post = a_video_post(world, a_file(source_url=PEER_PICTURE))

        found = posters(self.page(app, post))

        assert found and not any(found)
