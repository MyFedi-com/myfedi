"""Feeds do not load a peer's original image at full size when our resized copy could not be made.

The resizer takes a peer's image up to REMOTE_IMAGE_MAX_BYTES, with REMOTE_THUMBNAIL_PIXEL_CAP bounding the decoding.
When it gives up it sets `File.local_copy_failed`, and feeds then show no preview. A GIF (kept animated) and an SVG
(needs no resizing) are left alone and not marked. Until the resizer has run, or on a site that does not cache remote
images, feeds load the original. The post page always shows the image.
"""
import importlib.util
import json
import re
from pathlib import Path
from unittest.mock import patch

import pytest
from flask import current_app
from sqlalchemy import inspect

from app import db
from app.constants import POST_TYPE_ARTICLE, POST_TYPE_IMAGE, POST_TYPE_LINK, REMOTE_THUMBNAIL_PIXEL_CAP
from app.models import File, Site
from app.capped_fetch import MEDIA_MAX_BYTES, REMOTE_IMAGE_MAX_BYTES
from tests.conftest import forget_login
from tests.factories import make_community, make_file, make_instance, make_post, make_user
from tests import test_ap_make_image_sizes as sizes
from tests.test_ap_make_image_sizes import a_file, answered_with, image_bytes, run

MIGRATION = Path(__file__).resolve().parent.parent / 'migrations' / 'versions' / 'b7d2e4a6c813_file_local_copy_failed.py'
ORIGINAL = 'https://remote.test/media/huge.png'
env = sizes.env   # the resizer tests' fixture


def test_the_resizer_takes_bigger_images_than_other_media():
    assert REMOTE_IMAGE_MAX_BYTES == 40 * 1024 * 1024 > MEDIA_MAX_BYTES


class TestWhatTheResizerRecords:
    """When make_image_sizes_async sets `local_copy_failed`."""

    def test_a_copy_made_is_not_a_failure(self, env):
        stored = run(a_file(env), answered_with(image_bytes(800, 600)))
        assert stored.file_path and stored.local_copy_failed is False

    def test_an_unreachable_image_is_marked(self, env):
        stored = run(a_file(env), answered_with(b'', status=404))
        assert stored.file_path is None and stored.local_copy_failed is True

    def test_something_that_is_not_an_image_is_marked(self, env):
        stored = run(a_file(env), answered_with(b'<html></html>', content_type='text/html'))
        assert stored.local_copy_failed is True

    def test_a_fetch_that_raises_is_marked(self, env):
        file = a_file(env)
        with patch('app.shared.post_images.get_request', side_effect=OSError('refused')):
            from app.shared.post_images import make_image_sizes_async
            make_image_sizes_async(file.id, 50, 120, 'posts', False)
        db.session.expire_all()
        assert db.session.get(File, file.id).local_copy_failed is True

    def test_an_image_over_the_pixel_cap_is_marked_and_logged_without_failing_the_task(self, env, monkeypatch, caplog):
        monkeypatch.setattr('app.utils.REMOTE_THUMBNAIL_PIXEL_CAP', 100 * 100)
        file = a_file(env)
        with caplog.at_level('INFO', logger=current_app.logger.name):
            run(file, answered_with(image_bytes(200, 200)))
        assert f'no local copy of file {file.id}: 40000 pixels is over the remote thumbnail cap of 10000' in caplog.text
        db.session.expire_all()
        stored = db.session.get(File, file.id)
        assert stored.file_path is None and stored.local_copy_failed is True
        assert REMOTE_THUMBNAIL_PIXEL_CAP == 16_000_000

    def test_any_other_error_is_marked_and_still_raised(self, env):
        file = a_file(env)
        with patch('app.shared.post_images.Image.open', side_effect=ValueError('a fault')), \
                pytest.raises(ValueError, match='a fault'):
            run(file, answered_with(image_bytes(200, 200)))
        db.session.rollback()
        db.session.expire_all()
        assert db.session.get(File, file.id).local_copy_failed is True

    def test_a_gif_is_left_to_animate_and_not_marked(self, env):
        stored = run(a_file(env, 'https://remote.test/media/animated.gif'), answered_with(b'GIF89a'))
        assert stored.file_path is None and stored.local_copy_failed is False

    def test_an_svg_needs_no_copy_and_is_not_marked(self, env):
        stored = run(a_file(env), answered_with(b'<svg/>', content_type='image/svg+xml'))
        assert stored.file_path is None and stored.local_copy_failed is False

    def test_an_image_we_hold_already_is_not_marked(self, env):
        """The mark means no copy at all: one written earlier, or a thumbnail alone, keeps the image shown."""
        file = make_file(file_path='app/static/media/posts/ab/cd/kept.webp', source_url=ORIGINAL)
        stored = run(file, answered_with(b'', status=404))
        assert stored.local_copy_failed is False

    def test_a_row_with_no_source_is_not_marked(self, env):
        stored = run(make_file(file_path=None, source_url=None), answered_with(b'', status=404))
        assert stored.local_copy_failed is False


@pytest.mark.parametrize('file_path, thumbnail_path, failed, shown', [
    (None, None, False, True),                     # not resized yet, or the site does not cache remote images
    (None, None, True, False),                     # the resizer gave up: no preview
    ('app/static/media/posts/a.webp', None, True, True),   # copied after all, on a later try
    (None, 'app/static/media/posts/a_thumbnail.webp', True, True),
])
def test_when_a_feed_may_show_a_preview(file_path, thumbnail_path, failed, shown):
    file = File(file_path=file_path, thumbnail_path=thumbnail_path, local_copy_failed=failed, source_url=ORIGINAL)
    assert file.preview_available() is shown


@pytest.fixture
def feed(app, db_session, site):
    """(page, post_with): `page(query)` is the community feed's HTML for a member, and `post_with(type, failed, n)`
    stores a post whose image has no local copy."""
    make_instance('test.piefed.local', software='piefed')
    author = make_user(make_instance('remote.test'), 'poster')
    viewer = make_user(None, 'reader', local=True)
    community = make_community('memes')
    db.session.get(Site, 1).private_instance = False
    db.session.commit()

    def post_with(post_type, failed, n):
        post = make_post(community, author, f'https://remote.test/post/{n}', title=f'post {n}')
        post.type = post_type
        if post_type == POST_TYPE_LINK:
            post.url = f'https://news.example/{n}'
        post.image = File(source_url=f'https://remote.test/media/{n}.png', local_copy_failed=failed)
        db.session.commit()
        return post

    forget_login()
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(viewer.id)
        session['_fresh'] = True
    return lambda query='': client.get(f'/c/{community.name}{query}').get_data(as_text=True), post_with


@pytest.mark.parametrize('post_type', [POST_TYPE_IMAGE, POST_TYPE_LINK, POST_TYPE_ARTICLE])
def test_a_feed_leaves_out_an_original_the_resizer_gave_up_on(feed, post_type):
    page, post_with = feed
    given_up = post_with(post_type, True, 1)
    waiting = post_with(post_type, False, 2)

    html = page()

    assert f'/post/{given_up.id}' in html, 'the post itself is still listed'
    assert not re.search(r'<img[^>]*src="https://remote\.test/media/1\.png"', html)
    assert re.search(r'<img[^>]*src="https://remote\.test/media/2\.png"', html), 'a pending image still shows'
    assert waiting.image.preview_available()


def test_a_link_post_without_a_preview_keeps_its_link_to_the_article(feed):
    page, post_with = feed
    post_with(POST_TYPE_LINK, True, 1)
    html = page()
    assert re.search(r'<a href="https://news\.example/1"[^>]*class="post_link"[^>]*aria-label="Follow link"', html)


def _migration():
    spec = importlib.util.spec_from_file_location('file_local_copy_failed_migration', MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_revision_chain():
    migration = _migration()
    assert (migration.revision, migration.down_revision) == ('b7d2e4a6c813', 'a5c1e7f3b902')


def test_the_column_is_required_and_off(app, db_session):
    with db.engine.connect() as connection:
        columns = {found['name']: found for found in inspect(connection).get_columns('file')}
    assert columns['local_copy_failed']['nullable'] is False
    assert columns['local_copy_failed']['default'] == 'false'


@pytest.mark.parametrize('teaser', ['post/post_teaser/_macros.html', 'themes/dillo/post/post_teaser/_macros.html'])
def test_every_teaser_image_waits_for_a_preview(teaser):
    """Both themes' teasers: each block that shows a post's image asks preview_available() first. The low-bandwidth
    magnifier only links to the image, and loads nothing.
    """
    lines = (Path(__file__).resolve().parent.parent / 'app' / 'templates' / teaser).read_text().splitlines()
    # an if whose condition names the image; not the inline `{% if ... %}data-fid="{{ post.image_id }}"`, which only
    # marks an image already gated for the dimensions script
    gates = [(number, line) for number, line in enumerate(lines) if re.search(r'^\s*\{%-?\s*if[^%]*post\.image_id', line)]
    assert len(gates) >= 6
    for number, line in gates:
        if 'fe-magnify' in lines[number + 1]:
            continue
        assert 'post.image.preview_available()' in line, (teaser, number + 1)


@pytest.mark.parametrize('post_type', [POST_TYPE_IMAGE, POST_TYPE_LINK, POST_TYPE_ARTICLE])
def test_the_tile_layout_says_there_is_no_preview_instead_of_loading_the_original(feed, post_type):
    """Masonry and gallery views are image-first, so a tile says why there is no picture and links to the image, which
    loads only if the reader asks for it.
    """
    page, post_with = feed
    given_up = post_with(post_type, True, 1)
    waiting = post_with(post_type, False, 2)
    page_html = page('?layout=masonry')
    snippets = re.search(r'const htmlSnippets = \[(.*?)\];', page_html, re.S).group(1)
    # each tile is a JSON string the page's script lays out
    html = ''.join(json.loads(found) for found in re.findall(r'"(?:[^"\\]|\\.)*"', snippets))
    assert f'/post/{given_up.id}' in html
    assert not re.search(r'<img[^>]*src="https://remote\.test/media/1\.png"', html)
    tile = re.search(r'<div class="masonry_thumb masonry_no_preview[^"]*">(.*?)</div>', html, re.S).group(1)
    assert "We couldn't make a preview of this image." in tile
    target = 'https://remote.test/media/1.png'   # the image, even on a link post, whose url is the article
    assert re.search(rf'<a href="{re.escape(target)}" rel="nofollow ugc" target="_blank">Open the image</a>', tile)
    assert re.search(r'<img[^>]*src="https://remote\.test/media/2\.png"', html), 'a pending image still shows'
    assert waiting.image.preview_available()
