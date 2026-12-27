"""fixup_url in app/utils.py, which gives (thumbnail_url, embed_url) for a submitted link. It has two independent
halves: one fetches a PeerTube video's canonical id over HTTP, and the other rewrites YouTube URLs.

YouTube's URL formats have no specification, so the expectations here are the formats the code already handles.
"""
from unittest.mock import patch

import httpx
import pytest
import respx

from app.utils import fixup_url, get_request
from tests.factories import make_instance


def no_backoff():
    """Takes the wait out of get_request's retry, which sleeps 3 to 10 seconds. Tests assert on the mock whether a wait
    was asked for.
    """
    return patch('app.utils.sleep')


class TestNonYoutubePassesThrough:
    def test_an_unrelated_host_returns_the_url_unchanged_in_both_slots(self, app):
        with app.test_request_context('/'):
            thumbnail, embed = fixup_url('https://example.com/article')
        assert thumbnail == 'https://example.com/article'
        assert embed == 'https://example.com/article'


class TestYoutubeVideoForms:
    """Each row is one path shape a video's id is read from."""

    @pytest.mark.parametrize('url,video_id', [
        ('https://www.youtube.com/watch?v=abc123', 'abc123'),
        ('https://youtube.com/shorts/abc123', 'abc123'),
        ('https://youtu.be/abc123', 'abc123'),
        ('https://m.youtube.com/watch?v=abc123', 'abc123'),
        ('https://music.youtube.com/watch?v=abc123', 'abc123'),
    ])
    def test_a_video_url_yields_canonical_thumbnail_and_embed(self, app, url, video_id):
        with app.test_request_context('/'):
            thumbnail, embed = fixup_url(url)
        assert thumbnail == f'https://youtu.be/{video_id}'
        assert embed == f'https://www.youtube.com/watch?v={video_id}'


class TestTimestamps:
    """`start` wins over `t`, and either is passed on as `start`."""

    def test_a_start_parameter_is_appended(self, app):
        with app.test_request_context('/'):
            _, embed = fixup_url('https://www.youtube.com/watch?v=abc123&start=42')
        assert embed == 'https://www.youtube.com/watch?v=abc123&start=42'

    def test_a_t_parameter_is_appended_as_start(self, app):
        with app.test_request_context('/'):
            _, embed = fixup_url('https://www.youtube.com/watch?v=abc123&t=42')
        assert embed == 'https://www.youtube.com/watch?v=abc123&start=42'

    def test_start_takes_precedence_over_t(self, app):
        with app.test_request_context('/'):
            _, embed = fixup_url('https://www.youtube.com/watch?v=abc123&start=1&t=2')
        assert embed == 'https://www.youtube.com/watch?v=abc123&start=1'


class TestPassThroughYoutubeForms:
    """Playlists and posts keep their URL and get an empty thumbnail."""

    def test_a_playlist_returns_an_empty_thumbnail(self, app):
        url = 'https://www.youtube.com/playlist?list=PL123'
        with app.test_request_context('/'):
            thumbnail, embed = fixup_url(url)
        assert thumbnail == ''
        assert embed == url

    def test_a_post_returns_an_empty_thumbnail(self, app):
        url = 'https://www.youtube.com/post/abc123'
        with app.test_request_context('/'):
            thumbnail, embed = fixup_url(url)
        assert thumbnail == ''
        assert embed == url


class TestNoVideoId:
    """A YouTube address without a path has no video id, and must not reach the code that appends one."""

    def test_a_bare_youtube_host_returns_the_url_unchanged(self, app):
        url = 'https://youtube.com'
        with app.test_request_context('/'):
            thumbnail, embed = fixup_url(url)
        assert (thumbnail, embed) == (url, url)


class TestPeertube:
    """The PeerTube half runs only for a /w/ path on a known PeerTube instance, so a test seeds both the instance and
    the response.
    """

    def test_a_known_peertube_host_uses_the_canonical_id(self, app, db_session, http_mock):
        make_instance('peertube.example', software='peertube')
        url = 'https://peertube.example/w/aaaaaaaaaaaaaaaaaaaaaa'
        http_mock.get(url).respond(json={'id': 'https://peertube.example/videos/watch/real-id'})
        with app.test_request_context('/'):
            thumbnail, embed = fixup_url(url)
        assert embed == 'https://peertube.example/videos/watch/real-id'
        assert thumbnail == url

    def test_an_unknown_host_never_reaches_a_route_that_would_change_the_result(self, app, db_session):
        """The route would change the result if it were fetched. It has a router of its own, as the shared `http_mock`
        fails a test that leaves a route uncalled.
        """
        url = 'https://unknown.example/w/aaaaaaaaaaaaaaaaaaaaaa'
        with respx.mock(assert_all_called=False) as local_router:
            local_router.get(url).respond(
                json={'id': 'https://unknown.example/videos/watch/should-not-be-used'})
            with app.test_request_context('/'):
                thumbnail, embed = fixup_url(url)
        assert (thumbnail, embed) == (url, url)

    def test_a_non_200_response_leaves_the_embed_url_alone(self, app, db_session, http_mock):
        make_instance('peertube.example', software='peertube')
        url = 'https://peertube.example/w/aaaaaaaaaaaaaaaaaaaaaa'
        http_mock.get(url).respond(status_code=404)
        with app.test_request_context('/'):
            thumbnail, embed = fixup_url(url)
        assert embed == url

    def test_a_response_without_an_id_leaves_the_embed_url_alone(self, app, db_session, http_mock):
        make_instance('peertube.example', software='peertube')
        url = 'https://peertube.example/w/aaaaaaaaaaaaaaaaaaaaaa'
        http_mock.get(url).respond(json={'not_id': 'x'})
        with app.test_request_context('/'):
            thumbnail, embed = fixup_url(url)
        assert embed == url


class TestPeertubeErrorSwallowing:
    """What a PeerTube host sends or fails to send must not stop a post: the URL is then kept as it is. Only the
    exceptions that can happen are caught, `(ValueError, TypeError)` for the body and `httpx.HTTPError` for the
    transport, so that a harness's AssertionError still gets out.
    """

    def test_a_malformed_json_body_is_swallowed(self, app, db_session, http_mock):
        """A json.JSONDecodeError."""
        make_instance('peertube.example', software='peertube')
        url = 'https://peertube.example/w/aaaaaaaaaaaaaaaaaaaaaa'
        http_mock.get(url).respond(status_code=200, content=b'not json')
        with app.test_request_context('/'):
            thumbnail, embed = fixup_url(url)
        assert (thumbnail, embed) == (url, url)

    def test_a_body_that_is_not_valid_utf8_is_swallowed(self, app, db_session, http_mock):
        """A UnicodeDecodeError, which is a ValueError but not a JSONDecodeError."""
        make_instance('peertube.example', software='peertube')
        url = 'https://peertube.example/w/aaaaaaaaaaaaaaaaaaaaaa'
        http_mock.get(url).respond(status_code=200, content=b'\x80\x81\x82')
        with app.test_request_context('/'):
            thumbnail, embed = fixup_url(url)
        assert (thumbnail, embed) == (url, url)

    @pytest.mark.parametrize('body,why', [
        (b'null', "'id' in None raises on the membership test"),
        (b'5', "'id' in 5 raises on the membership test"),
        (b'"a valid id string"', "the membership test passes, the subscript raises"),
    ])
    def test_a_json_body_that_is_not_a_mapping_is_swallowed(self, app, db_session, http_mock,
                                                            body, why):
        """A TypeError."""
        make_instance('peertube.example', software='peertube')
        url = 'https://peertube.example/w/aaaaaaaaaaaaaaaaaaaaaa'
        http_mock.get(url).respond(status_code=200, content=body)
        with app.test_request_context('/'):
            thumbnail, embed = fixup_url(url)
        assert (thumbnail, embed) == (url, url), why

    def test_a_transport_failure_is_swallowed(self, app, db_session, http_mock):
        """fixup_url runs on a request, so get_request does not wait and retry."""
        make_instance('peertube.example', software='peertube')
        url = 'https://peertube.example/w/aaaaaaaaaaaaaaaaaaaaaa'
        http_mock.get(url).mock(side_effect=httpx.ConnectError('boom'))
        with app.test_request_context('/'):
            with no_backoff() as waited:
                thumbnail, embed = fixup_url(url)
        assert (thumbnail, embed) == (url, url)
        assert waited.call_count == 0

    def test_a_read_failure_on_both_attempts_is_swallowed(self, app, db_session, http_mock):
        """httpx.ReadError has an arm of its own in get_request. fixup_url asks for no retry, so there is one attempt
        and no wait.
        """
        make_instance('peertube.example', software='peertube')
        url = 'https://peertube.example/w/aaaaaaaaaaaaaaaaaaaaaa'
        http_mock.get(url).mock(side_effect=httpx.ReadError('boom'))
        with app.test_request_context('/'):
            with no_backoff() as waited:
                thumbnail, embed = fixup_url(url)
        assert (thumbnail, embed) == (url, url)
        assert waited.call_count == 0


class TestGetRequestNormalisesTransportFailure:
    """fixup_url and other callers catch httpx.HTTPError only, so get_request must raise nothing else for a failed
    fetch.
    """

    def test_a_read_failure_on_both_attempts_raises_an_http_error(self, app, http_mock):
        url = 'https://peertube.example/w/aaaaaaaaaaaaaaaaaaaaaa'
        http_mock.get(url).mock(side_effect=httpx.ReadError('boom'))
        with app.test_request_context('/'):
            with no_backoff() as waited:
                with pytest.raises(httpx.HTTPError):
                    get_request(url, retry=True)  # only a housekeeping task asks for the retry
        assert waited.call_count == 1
