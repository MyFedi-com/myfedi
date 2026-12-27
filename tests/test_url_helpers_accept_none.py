"""The helpers that may be given a `Post.url` answer for `None` and `''` rather than raising.

`Post.url` is None whenever ingress refused a url, and `post.type` may still say VIDEO or LINK, so any consumer can meet
it. An `except ValueError` around urlparse does not cover this: `urlparse(None)` returns a result whose members are
bytes, and the first str method called on them raises TypeError. The expected answer is the one the helper gives for a
url it cannot read. Both falsy values are pinned so that a check is not narrowed to `is None`.

`inbox_domain` and `extract_domain_and_actor` are left out: they take an inbox or actor url, never `post.url`.
"""

import pytest

from app.models import Post
from app.post.util import url_needs_archive
from app.utils import (domain_from_url, fixup_url, is_image_url, is_local_image_url, is_video_url,
                       mimetype_from_url, remove_tracking_from_link)

FALSY = [None, '']


class TestIsVideoUrl:
    """See tests/test_post_edit_null_url.py for the page this helper once broke."""

    @pytest.mark.parametrize('url', FALSY)
    def test_returns_false(self, url):
        assert is_video_url(url) is False

    def test_an_ordinary_video_url_is_still_recognised(self):
        """A check placed too wide would return False for everything and still pass the test above."""
        assert is_video_url('https://vid.example/clip.mp4') is True


class TestIsImageUrl:
    """None and '' are not images, and are answered without a request."""

    @pytest.mark.parametrize('url', FALSY)
    def test_returns_false_without_a_head_request(self, url, block_outbound_http):
        """The autouse `block_outbound_http` fixture registers no routes, so this also proves that the check comes
        before `mime_type_using_head`.
        """
        assert is_image_url(url) is False

    def test_an_ordinary_image_url_is_still_recognised(self, app, http_mock):
        """`app` is needed for mime_type_using_head's `@cache.memoize`. The 404 sends is_image_url on to the extension,
        the code that the falsy check guards.
        """
        http_mock.head('https://img.example/pic.png').respond(404)
        assert is_image_url('https://img.example/pic.png') is True


class TestIsLocalImageUrl:
    """Covered by is_image_url's own check."""

    @pytest.mark.parametrize('url', FALSY)
    def test_is_local_image_url_delegates_its_none_answer(self, url):
        """It has no check of its own: its first statement is `if not is_image_url(url)`. Without that it would reach
        `furl(None).host`.
        """
        assert is_local_image_url(url) is False


class TestMimetypeFromUrl:
    """No url has no mimetype."""

    @pytest.mark.parametrize('url', FALSY)
    def test_returns_none(self, url):
        assert mimetype_from_url(url) is None

    def test_an_ordinary_url_still_yields_its_mimetype(self):
        assert mimetype_from_url('https://ex.example/a.png') == 'image/png'


class TestDomainFromUrl:
    """No url has no domain."""

    @pytest.mark.parametrize('url', FALSY)
    def test_returns_none_without_touching_the_database(self, url):
        """There is no db_session fixture on purpose: a query on Domain would raise here, so this proves the check
        returns first.
        """
        assert domain_from_url(url) is None


class TestRemoveTrackingFromLink:
    """No url comes back as it went in."""

    @pytest.mark.parametrize('url', FALSY)
    def test_returns_its_input_unchanged(self, url):
        assert remove_tracking_from_link(url) == url

    def test_a_youtu_be_link_is_still_rewritten(self):
        """The one branch that calls str methods on the parse result. A check placed too wide would skip it."""
        assert remove_tracking_from_link('https://youtu.be/abc123') == 'https://youtube.com/watch?v=abc123'


class TestFixupUrl:
    """No url comes back as both the thumbnail and the embed url."""

    @pytest.mark.parametrize('url', FALSY)
    def test_returns_its_input_twice(self, url):
        assert fixup_url(url) == (url, url)

    def test_an_ordinary_youtube_url_is_still_fixed_up(self, app):
        """A check placed too wide would return the url twice here as well."""
        thumbnail_url, embed_url = fixup_url('https://youtube.com/watch?v=abc123')
        assert thumbnail_url == 'https://youtu.be/abc123'


class TestUrlNeedsArchive:
    """No url needs no archive link."""

    @pytest.mark.parametrize('url', FALSY)
    def test_returns_false(self, url):
        assert url_needs_archive(url) is False

    def test_a_paywalled_host_still_needs_an_archive_link(self):
        assert url_needs_archive('https://www.nytimes.com/2026/an-article') is True


class TestYoutubeCanEmbed:
    """The three youtube methods of `Post`. A bare `Post()` with no session is enough: they read only `self.url`. The
    templates test `post.url` before calling them, so this is asserted here rather than through a route.
    """

    @pytest.mark.parametrize('url', FALSY)
    def test_all_three_youtube_helpers_answer_for_a_falsy_url(self, url):
        post = Post(url=url)
        assert post.youtube_can_embed() is False
        assert post.youtube_embed() == ''
        assert post.youtube_video_id() == ''

    def test_an_ordinary_youtube_url_still_embeds(self):
        post = Post(url='https://youtube.com/watch?v=abc123')
        assert post.youtube_can_embed() is True
        assert post.youtube_video_id() == 'abc123'
