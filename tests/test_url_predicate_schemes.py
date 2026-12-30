"""Predicates that classify a url by its text must look at its scheme first: is_video_url, is_video_hosting_site and
`File.is_image`.

In a `javascript:` url everything after the colon is the path, so whoever writes the url also chooses its extension. The
last tests read the source of app/ and hold every function that sniffs file extensions to the same rule, or to a stated
exemption.
"""
import ast
import pathlib

import pytest

from app.utils import is_image_url, is_video_hosting_site, is_video_url
from tests.app_source import app_trees

APP = pathlib.Path(__file__).resolve().parent.parent / 'app'

UNSAFE = [
    'javascript:x/y.mp4',
    'JavaScript:x/y.mp4',
    ' javascript:x/y.mp4',
    'java\tscript:x/y.mp4',
    'vbscript:x/y.webm',
    'livescript:x/y.mp4',
    'mocha:x/y.mp4',
    'data:video/mp4;base64,AAAA/x.mp4',
]


@pytest.fixture(autouse=True)
def no_head(monkeypatch):
    """is_image_url asks the network through mime_type_using_head; no test here may depend on a request."""
    monkeypatch.setattr('app.utils.mime_type_using_head', lambda url: '')


class TestIsVideoUrl:
    """A video by its extension, whatever the host, unless the scheme is unsafe."""

    @pytest.mark.parametrize('url', UNSAFE)
    def test_a_url_naming_an_unsafe_scheme_is_not_a_video(self, app, url):
        assert is_video_url(url) is False

    @pytest.mark.parametrize('url', ['https://example.test/clip.mp4',
                                     'http://example.test/clip.webm',
                                     'app/static/media/posts/ab/cd/clip.mp4',
                                     '/static/media/posts/ab/cd/clip.webm'])
    def test_a_real_video_url_is_still_a_video(self, app, url):
        """The last two rows are the shape `process_upload` returns without S3, which is why unsafe schemes are blocked
        rather than only http(s) allowed.
        """
        assert is_video_url(url) is True

    def test_a_url_with_no_video_extension_is_still_not_a_video(self, app):
        assert is_video_url('https://example.test/page.html') is False

    def test_the_bare_scheme_was_already_refused(self, app):
        """This obvious probe has no video extension, so it does not test the scheme check at all."""
        assert is_video_url('javascript:alert(1)') is False


class TestIsVideoHostingSite:
    """A listed host's prefix, or 'videos/watch' anywhere in an http(s) url for PeerTube."""

    @pytest.mark.parametrize('url', ['javascript:videos/watch',
                                     'javascript:alert(1)/videos/watch/1',
                                     'data:text/html,videos/watch',
                                     'vbscript:videos/watch'])
    def test_an_unsafe_scheme_is_not_a_video_hosting_site(self, app, url):
        assert is_video_hosting_site(url) is False

    @pytest.mark.parametrize('url', ['https://peertube.example/videos/watch/abc',
                                     'http://peertube.example/videos/watch/abc',
                                     'https://youtube.com/watch?v=abc',
                                     'https://youtu.be/abc',
                                     'https://vimeo.com/1',
                                     'https://streamable.com/1',
                                     'https://www.redgifs.com/watch/x'])
    def test_the_real_hosts_still_match(self, app, url):
        """Both PeerTube rows matter: an instance may be served over plain http."""
        assert is_video_hosting_site(url) is True

    def test_a_relative_url_carrying_the_substring_no_longer_matches(self, app):
        assert is_video_hosting_site('//evil.example/videos/watch/1') is False
        assert is_video_hosting_site('/videos/watch/1') is False

    def test_an_ordinary_url_is_still_not_one(self, app):
        assert is_video_hosting_site('https://example.test/article') is False


class TestFileIsImage:
    """`File.is_image` judges `thumbnail_url()`, which falls back to `source_url`, a value that a peer or an API client
    may have supplied. The admin's media page shows a link when it answers True.
    """

    def _file(self, source_url):
        from app.models import File

        return File(source_url=source_url)

    @pytest.mark.parametrize('url', ['javascript:alert(1)/x.png',
                                     'JavaScript:alert(1)/x.png',
                                     'data:image/svg+xml,<svg/>.png',
                                     'vbscript:x/y.png'])
    def test_a_file_whose_source_url_names_an_unsafe_scheme_is_not_an_image(self, app, url):
        assert self._file(url).is_image() is False

    @pytest.mark.parametrize('url', ['https://example.test/pic.png',
                                     'http://example.test/pic.jpeg'])
    def test_a_real_image_file_still_is_one(self, app, url):
        assert self._file(url).is_image() is True

    def test_a_locally_stored_file_is_unaffected(self, app):
        """With a `thumbnail_path`, `thumbnail_url()` returns our own url and `source_url` is never read."""
        from app.models import File

        f = File(thumbnail_path='app/static/media/posts/ab/cd/x.png')

        assert f.is_image() is True


def _extension_sniffing_functions():
    """Every function in app/ that calls `endswith` and holds a list of file extensions, with whether it also calls
    `has_unsafe_url_scheme`. It reads the syntax tree, so a call spelled over several lines is found too.
    """
    found = []
    for path, _source, tree in app_trees():
        for fn in [n for n in ast.walk(tree)
                   if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            # The list is looked for anywhere in the function: `any(path.endswith(ext) for ext in extensions)` passes a
            # variable to endswith, not a literal.
            extension_lists = [
                node for node in ast.walk(fn)
                if isinstance(node, (ast.Tuple, ast.List)) and node.elts
                and all(isinstance(e, ast.Constant) and isinstance(e.value, str)
                        and e.value.startswith('.') for e in node.elts)]
            sniffs = bool(extension_lists) and any(
                isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == 'endswith' for node in ast.walk(fn))
            if not sniffs:
                continue
            # By name, or through a module: app.models calls it as `app_pkg.utils.has_unsafe_url_scheme`.
            guards = any(isinstance(n, ast.Call) and (
                (isinstance(n.func, ast.Name) and n.func.id == 'has_unsafe_url_scheme')
                or (isinstance(n.func, ast.Attribute) and n.func.attr == 'has_unsafe_url_scheme'))
                for n in ast.walk(fn))
            found.append((path.relative_to(APP.parent).as_posix(), fn.lineno, fn.name,
                          guards))
    return found


def test_every_extension_sniffing_predicate_checks_the_scheme_first():
    """A new predicate that forgets the scheme fails here. A function that sniffs extensions for another reason goes in
    `exempt`, with that reason.
    """
    exempt = {
        # An uploaded file's own name, which has no scheme and never becomes an href:
        ('app/shared/upload.py', 'process_upload'),
        ('app/utils.py', 'guess_mime_type'),
        # `request.path`, which has no scheme, tested only to skip a CmsPage lookup for static files.
        ('app/errors/handlers.py', 'not_found_error'),
        # The extensions of the file a post may carry.
        ('app/shared/post.py', 'make_post'),
        ('app/shared/post.py', 'edit_post'),
        # The upload itself, for a single image and for each album picture.
        ('app/shared/post.py', 'store_post_image'),
        # An upload's own name, to pass over .svg, .gif and .avif.
        ('app/community/forms.py', 'is_chan_screenshot'),
        # A `source_url` already stored and already fetched, asked only how to resize it. Its scheme was checked when it
        # was stored.
        ('app/shared/post_images.py', '_make_image_sizes'),
        # The local path of a stored upload's copy, asked only which container ffmpeg writes.
        ('app/shared/ffmpeg.py', 'strip_metadata'),
        ('app/shared/ffmpeg.py', '_copy_streams'),
    }

    unguarded = [row for row in _extension_sniffing_functions()
                 if not row[3] and (row[0], row[2]) not in exempt]

    assert unguarded == [], (
        'these classify a url by its extension without checking its scheme: '
        + '; '.join(f'{p}:{line} {name}' for p, line, name, _ in unguarded))


def test_the_sweep_finds_the_predicates_this_file_is_about():
    """A sweep that found nothing would make the test above pass for the wrong reason."""
    names = {(p, name) for p, _, name, _ in _extension_sniffing_functions()}

    assert ('app/utils.py', 'is_image_url') in names
    assert ('app/utils.py', 'is_video_url') in names


def test_the_two_video_predicates_are_the_ones_this_round_changed():
    """The exact text of the two video predicates' scheme checks in app/utils.py."""
    source = (APP / 'utils.py').read_text()

    assert source.count('if has_unsafe_url_scheme(url):') >= 2
    assert "if url.lower().startswith(('http://', 'https://')) and 'videos/watch' in url:" \
        in source
