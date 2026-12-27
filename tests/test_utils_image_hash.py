"""`retrieve_image_hash` in app/utils.py asks the configured `IMAGE_HASHING_ENDPOINT` for an image's PDQ hash, which
`hash_matches_blocked_image` compares with the blocked ones.

An endpoint can answer 200 with anything. Whatever cannot be read as a hash must count as no hash, never an exception:
`new_post` calls this, and an exception there would lose the whole federated post.
"""
import httpx
import pytest
import respx
from flask import current_app, g

from app import db
from app.models import Site
from app.utils import retrieve_image_hash

ENDPOINT = 'https://hash.example/hash'


@pytest.fixture
def env(app, api_baseline, monkeypatch):
    """The app with a hashing endpoint configured, and the sleep between 429 retries removed."""
    from types import SimpleNamespace

    g.admin_ids = []
    g.site = db.session.get(Site, 1)
    monkeypatch.setitem(current_app.config, 'IMAGE_HASHING_ENDPOINT', ENDPOINT)
    import app.utils as utils
    monkeypatch.setattr(utils, 'sleep', lambda seconds: None)
    return SimpleNamespace(app=app)


def ask(url_suffix, **response):
    """One lookup. The function is memoized, so every case needs its own url."""
    url = f'https://images.example/{url_suffix}.png'
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(url__startswith=ENDPOINT).mock(
            return_value=httpx.Response(**response))
        return retrieve_image_hash(url), route


class TestAnAnswerItCanUse:
    """A 200 whose quality is good enough gives the hash."""

    def test_a_hash_of_good_quality(self, env):
        answer, _route = ask('good', status_code=200,
                             json={'quality': 90, 'pdq_hash_binary': '0101'})
        assert answer == '0101'

    def test_quality_exactly_at_the_threshold(self, env):
        answer, _route = ask('exactly', status_code=200,
                             json={'quality': 70, 'pdq_hash_binary': '1100'})
        assert answer == '1100'

    def test_a_float_quality(self, env):
        answer, _route = ask('float', status_code=200,
                             json={'quality': 70.5, 'pdq_hash_binary': '1'})
        assert answer == '1'

    def test_the_image_url_is_passed_to_the_endpoint(self, env):
        _answer, route = ask('passed', status_code=200,
                             json={'quality': 90, 'pdq_hash_binary': '0101'})
        assert 'images.example%2Fpassed.png' in str(route.calls[0].request.url) \
            or 'images.example/passed.png' in str(route.calls[0].request.url)


class TestAnAnswerItCannotUse:
    """Every answer that gives no hash; all are caught inside the function, whose callers only test the result."""

    def test_quality_below_the_threshold(self, env):
        answer, _route = ask('low', status_code=200,
                             json={'quality': 10, 'pdq_hash_binary': '0101'})
        assert answer is None

    def test_no_quality_at_all(self, env):
        answer, _route = ask('noquality', status_code=200,
                             json={'pdq_hash_binary': '0101'})
        assert answer is None

    def test_no_hash_in_a_good_answer(self, env):
        """The answer is `''` rather than None. Callers treat them alike, and `''` matches no blocked image."""
        from app.utils import hash_matches_blocked_image

        answer, _route = ask('nohash', status_code=200, json={'quality': 90})
        assert answer == ''
        assert hash_matches_blocked_image('') is False

    @pytest.mark.parametrize('quality', ['high', None, [], {}, True, False])
    def test_a_quality_that_is_not_a_number(self, env, quality):
        """Comparing a string or null with the threshold would raise TypeError. A boolean passes the number check,
        since `True` is an int, but is below the threshold.
        """
        answer, _route = ask(f'quality_{quality!r}', status_code=200,
                             json={'quality': quality, 'pdq_hash_binary': '0101'})
        assert answer is None

    def test_a_hash_that_is_not_a_string(self, env):
        answer, _route = ask('hashnum', status_code=200,
                             json={'quality': 90, 'pdq_hash_binary': 1010})
        assert answer is None

    def test_a_body_that_is_not_json(self, env):
        """`JSONDecodeError` is not an `httpx.HTTPError`, so it needs its own handling."""
        answer, _route = ask('nojson', status_code=200, text='<html>nope</html>')
        assert answer is None

    def test_an_empty_body(self, env):
        answer, _route = ask('empty', status_code=200, text='')
        assert answer is None

    @pytest.mark.parametrize('payload', [[1, 2], 'a string', 5, None, True])
    def test_json_that_is_not_an_object(self, env, payload):
        answer, _route = ask(f'shape_{payload!r}', status_code=200, json=payload)
        assert answer is None

    @pytest.mark.parametrize('status', [400, 403, 404, 500, 502, 503])
    def test_a_status_that_is_not_200(self, env, status):
        answer, _route = ask(f'status{status}', status_code=status, text='no')
        assert answer is None


class TestWhenTheEndpointIsUnreachable:
    """One lookup whose request raises `error`."""

    def _failing(self, url_suffix, error):
        """Ask for a hash while the endpoint fails with `error`."""
        url = f'https://images.example/{url_suffix}.png'
        with respx.mock(assert_all_called=False) as mock:
            mock.get(url__startswith=ENDPOINT).mock(side_effect=error)
            return retrieve_image_hash(url)

    def test_a_read_error(self, env):
        assert self._failing('readerror', httpx.ReadError('boom')) is None

    def test_a_connect_error(self, env):
        assert self._failing('connect', httpx.ConnectError('refused')) is None

    def test_a_timeout(self, env):
        assert self._failing('timeout', httpx.ReadTimeout('too slow')) is None

    def test_the_read_error_clause_is_gone_from_this_function(self, env):
        """A separate `ReadError` clause after `HTTPError` could never run. Only this function's source is read,
        because `get_request` has a `ReadError` clause of its own that it needs.
        """
        import inspect

        from app.utils import retrieve_image_hash as target

        source = inspect.getsource(target.uncached if hasattr(target, 'uncached')
                                   else target)
        assert 'except httpx.ReadError' not in source
        assert 'except httpx.HTTPError' in source

    def test_read_error_really_is_an_http_error(self, env):
        """The premise of the test above."""
        assert issubclass(httpx.ReadError, httpx.HTTPError)


class TestWhenTheEndpointIsBusy:
    """A 429 is retried."""

    def test_a_429_is_retried_and_then_given_up_on(self, env):
        url = 'https://images.example/busy.png'
        with respx.mock(assert_all_called=False) as mock:
            route = mock.get(url__startswith=ENDPOINT).mock(
                return_value=httpx.Response(429, text='slow down'))
            answer = retrieve_image_hash(url)
        assert answer is None
        assert len(route.calls) == 3, 'one attempt plus two retries'

    def test_a_429_followed_by_an_answer(self, env):
        url = 'https://images.example/busythenfine.png'
        answers = [httpx.Response(429, text='slow down'),
                   httpx.Response(200, json={'quality': 90,
                                             'pdq_hash_binary': '0101'})]
        with respx.mock(assert_all_called=False) as mock:
            route = mock.get(url__startswith=ENDPOINT).mock(
                side_effect=answers)
            assert retrieve_image_hash(url) == '0101'
        assert len(route.calls) == 2

    def test_a_429_whose_retry_returns_something_unreadable(self, env):
        url = 'https://images.example/busythenjunk.png'
        answers = [httpx.Response(429, text='slow down'),
                   httpx.Response(200, text='<html>nope</html>')]
        with respx.mock(assert_all_called=False) as mock:
            mock.get(url__startswith=ENDPOINT).mock(side_effect=answers)
            assert retrieve_image_hash(url) is None
