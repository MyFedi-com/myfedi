"""`remote_object_to_json` (app/activitypub/fetch.py): the JSON object at a url as a dict, or None for anything else.

A 401 is answered with a signed fetch, and one more in the other signature format if that is refused too. The key is the
instance actor's, which `seed_signing_site` provides. Each fetch is capped in size and time, follows no redirect, and is
tried once more after a transport error.

`no_real_sleeping` removes the pause before that second try.
"""
import time
from types import SimpleNamespace

import httpx
import pytest

from app.activitypub.fetch import OBJECT_MAX_BYTES, remote_object_to_json
from tests.factories import PEER_OBJECT_URI, seed_signing_site

URI = PEER_OBJECT_URI

pytestmark = pytest.mark.usefixtures('no_real_sleeping')


class TestSuccessfulPlainFetch:
    """The plain fetch that succeeds."""

    def test_a_200_response_with_valid_json_returns_the_parsed_dict(self, app, db_session, http_mock):
        http_mock.get(URI).respond(200, json={'type': 'Note', 'id': URI})
        assert remote_object_to_json(URI) == {'type': 'Note', 'id': URI}


class TestUnparseableBody:
    """A 200 whose body is not JSON."""

    def test_a_200_response_with_an_unparseable_body_returns_none(self, app, db_session, http_mock):
        http_mock.get(URI).respond(200, content=b'not json', headers={'content-type': 'application/json'})
        assert remote_object_to_json(URI) is None


class TestOtherStatusCodes:
    """No route beyond the one is registered, so a second fetch would fail the test."""

    def test_a_404_response_returns_none(self, app, db_session, http_mock):
        http_mock.get(URI).respond(404, json={'error': 'not found', 'id': URI})
        assert remote_object_to_json(URI) is None


class TestUnsignedTransportFailureRetry:
    """get_request_capped has no retry of its own, so one failure in the list is one attempt."""

    def test_a_transport_failure_then_a_successful_retry_returns_the_parsed_dict(self, app, db_session, http_mock):
        http_mock.get(URI).mock(side_effect=[
            httpx.ConnectError('boom'),
            httpx.Response(200, json={'type': 'Note', 'id': URI}),
        ])
        assert remote_object_to_json(URI) == {'type': 'Note', 'id': URI}

    def test_two_transport_failures_returns_none(self, app, db_session, http_mock):
        route = http_mock.get(URI).mock(side_effect=[
            httpx.ConnectError('boom'),
            httpx.ConnectError('boom'),
        ])
        assert remote_object_to_json(URI) is None
        assert route.call_count == 2


class TestSignedRetryOnUnauthorized:
    """The plain and the signed fetch share one route, so the first entry of `side_effect` answers the plain fetch and
    the later ones the signed.
    """

    def test_a_401_then_a_successful_signed_fetch_returns_the_parsed_dict(self, app, db_session, http_mock):
        seed_signing_site()
        http_mock.get(URI).mock(side_effect=[
            httpx.Response(401),
            httpx.Response(200, json={'type': 'Note', 'id': URI, 'via': 'signed'}),
        ])
        assert remote_object_to_json(URI) == {'type': 'Note', 'id': URI, 'via': 'signed'}

    def test_a_401_then_an_unparseable_signed_body_returns_none(self, app, db_session, http_mock):
        seed_signing_site()
        http_mock.get(URI).mock(side_effect=[
            httpx.Response(401),
            httpx.Response(200, content=b'not json', headers={'content-type': 'application/json'}),
        ])
        assert remote_object_to_json(URI) is None

    def test_signed_fetch_transport_failure_then_a_successful_retry_returns_the_parsed_dict(self, app, db_session, http_mock):
        seed_signing_site()
        http_mock.get(URI).mock(side_effect=[
            httpx.Response(401),
            httpx.ConnectError('boom'),
            httpx.Response(200, json={'type': 'Note', 'id': URI, 'via': 'signed-retry'}),
        ])
        assert remote_object_to_json(URI) == {'type': 'Note', 'id': URI, 'via': 'signed-retry'}

    def test_a_401_then_the_signed_request_also_failing_returns_none(self, app, db_session, http_mock):
        seed_signing_site()
        http_mock.get(URI).mock(side_effect=[
            httpx.Response(401),
            httpx.ConnectError('boom'),
            httpx.ConnectError('boom'),
        ])
        assert remote_object_to_json(URI) is None


def _endless(pulled):
    """A body without an end. `pulled` counts the chunks that were read."""
    while True:
        pulled.append(1)
        yield b' ' * 65536


class TestCappedFetch:
    """A hostile origin's huge or slow body is cut off, not buffered."""

    def test_a_huge_unsigned_body_returns_none_unbuffered(self, app, db_session, http_mock):
        pulled = []
        http_mock.get(URI).respond(200, content=_endless(pulled))

        assert remote_object_to_json(URI) is None
        assert len(pulled) * 65536 <= OBJECT_MAX_BYTES + 65536

    def test_a_huge_body_on_the_unsigned_retry_returns_none_unbuffered(self, app, db_session, http_mock):
        pulled = []
        http_mock.get(URI).mock(side_effect=[httpx.ConnectError('boom'), httpx.Response(200, content=_endless(pulled))])

        assert remote_object_to_json(URI) is None
        assert len(pulled) * 65536 <= OBJECT_MAX_BYTES + 65536

    def test_a_huge_signed_body_returns_none_unbuffered(self, app, db_session, http_mock):
        seed_signing_site()
        pulled = []
        http_mock.get(URI).mock(side_effect=[httpx.Response(401), httpx.Response(200, content=_endless(pulled))])

        assert remote_object_to_json(URI) is None
        assert len(pulled) * 65536 <= OBJECT_MAX_BYTES + 65536

    def test_a_slow_unsigned_body_is_cut_at_the_wall_clock(self, app, db_session, http_mock, monkeypatch):
        now = [1000.0]
        for module in ('app.utils', 'app.capped_fetch'):  # both read the clock
            monkeypatch.setattr(f'{module}.time', SimpleNamespace(**{**vars(time), 'monotonic': lambda: now[0]}))
        pulled = []

        def trickle():
            for _ in range(1000):
                pulled.append(1)
                now[0] += 5  # five fake seconds per byte
                yield b' '

        http_mock.get(URI).respond(200, content=trickle())

        assert remote_object_to_json(URI) is None
        assert len(pulled) <= 5

    def test_a_slow_signed_body_is_cut_at_the_wall_clock(self, app, db_session, http_mock, monkeypatch):
        seed_signing_site()
        now = [1000.0]
        for module in ('app.utils', 'app.capped_fetch'):  # both read the clock
            monkeypatch.setattr(f'{module}.time', SimpleNamespace(**{**vars(time), 'monotonic': lambda: now[0]}))
        pulled = []

        def trickle():
            for _ in range(1000):
                pulled.append(1)
                now[0] += 5
                yield b' '

        http_mock.get(URI).mock(side_effect=[httpx.Response(401), httpx.Response(200, content=trickle())])

        assert remote_object_to_json(URI) is None
        assert len(pulled) <= 5

    def test_a_redirect_is_not_followed(self, app, db_session, http_mock):
        """No route serves the Location, so following it would fail the test."""
        route = http_mock.get(URI).respond(302, headers={'Location': 'https://elsewhere.example/x'})

        assert remote_object_to_json(URI) is None
        assert route.call_count == 1

    def test_a_signed_redirect_is_not_followed(self, app, db_session, http_mock):
        seed_signing_site()
        route = http_mock.get(URI).mock(side_effect=[
            httpx.Response(401), httpx.Response(302, headers={'Location': 'https://elsewhere.example/x'})])

        assert remote_object_to_json(URI) is None
        assert route.call_count == 2

    def test_a_signed_404_with_a_json_body_returns_none(self, app, db_session, http_mock):
        """The status decides, not the body."""
        seed_signing_site()
        http_mock.get(URI).mock(side_effect=[
            httpx.Response(401), httpx.Response(404, json={'type': 'Note', 'id': URI})])

        assert remote_object_to_json(URI) is None

    def test_a_peer_refusing_both_signature_formats_gets_exactly_two_signed_requests(self, app, db_session,
                                                                                     http_mock):
        seed_signing_site()
        route = http_mock.get(URI).respond(401)

        assert remote_object_to_json(URI) is None
        assert ['signature' in call.request.headers for call in route.calls] == [False, True, True]

    @pytest.mark.parametrize('body', [b'[1, 2]', b'"a string"', b'null', b'3'])
    def test_json_that_is_not_an_object_returns_none(self, app, db_session, http_mock, body):
        http_mock.get(URI).respond(200, content=body)

        assert remote_object_to_json(URI) is None

    def test_signed_json_that_is_not_an_object_returns_none(self, app, db_session, http_mock):
        seed_signing_site()
        http_mock.get(URI).mock(side_effect=[httpx.Response(401), httpx.Response(200, content=b'[1]')])

        assert remote_object_to_json(URI) is None

    def test_a_deeply_nested_body_returns_none_rather_than_raising(self, app, db_session, http_mock):
        http_mock.get(URI).respond(200, content=b'[' * 100000 + b']' * 100000)

        assert remote_object_to_json(URI) is None

    def test_a_401_without_a_site_row_returns_none(self, app, db_session, http_mock):
        route = http_mock.get(URI).respond(401)

        assert remote_object_to_json(URI) is None
        assert route.call_count == 1


