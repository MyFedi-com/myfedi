"""A peer whose web server compares Accept with the one string `application/activity+json` answers our two-form Accept
(AP_FETCH_ACCEPT) with its web page, status 200. An unsigned ActivityPub GET answered that way is asked once more with
that one type, in get_request and get_request_capped, so every fetch of an object or an actor is covered."""
import httpx
import pytest

import app.utils as utils
from app.activitypub.actor import fetch_remote_actor_data
from app.activitypub.signature import signed_get_capped
from app.activitypub.fetch import fetch_object_capped
from app.constants import AP_FETCH_ACCEPT, AP_MEDIA_TYPE
from app.utils import get_request, get_request_capped
from tests.factories import a_keypair

URI = 'https://strict.example/post/1'
DOCUMENT = {'id': URI, 'type': 'Page'}
PAGE = '<!DOCTYPE html><html></html>'


def _page():
    return httpx.Response(200, html=PAGE)


def _strict(request):
    """The peer: ActivityPub for the one exact Accept, its web page for any other."""
    if request.headers['Accept'] == AP_MEDIA_TYPE:
        return httpx.Response(200, json=DOCUMENT, headers={'Content-Type': AP_MEDIA_TYPE})
    return _page()


def _accepts(route):
    return [call.request.headers['Accept'] for call in route.calls]


def test_an_object_is_read_from_a_peer_that_takes_only_the_one_type(app, db_session, http_mock):
    route = http_mock.get(URI).mock(side_effect=_strict)

    assert fetch_object_capped(URI) == (DOCUMENT, None)
    assert _accepts(route) == [AP_FETCH_ACCEPT, AP_MEDIA_TYPE]


def test_an_actor_is_read_from_a_peer_that_takes_only_the_one_type(app, db_session, http_mock):
    route = http_mock.get(URI).mock(side_effect=_strict)

    assert fetch_remote_actor_data(URI) == DOCUMENT
    assert _accepts(route) == [AP_FETCH_ACCEPT, AP_MEDIA_TYPE]


def test_the_status_alone_is_asked_for_again_too(app, db_session, http_mock):
    """The Delete check reads no body (max_bytes=0): the web page of a deleted post can be a 200, its document a 410."""
    http_mock.get(URI).mock(side_effect=[_page(), httpx.Response(410)])

    assert get_request_capped(URI, 0, headers={'Accept': AP_FETCH_ACCEPT}) == (410, b'')


def test_a_peer_that_only_has_a_web_page_is_asked_twice_and_no_more(app, db_session, http_mock):
    route = http_mock.get(URI).mock(side_effect=lambda request: _page())

    assert fetch_object_capped(URI) == (
        None, f'the object response was not JSON: {URI} answered with a web page without a title')
    assert get_request(URI, headers={'Accept': AP_FETCH_ACCEPT}).text == PAGE
    assert _accepts(route) == [AP_FETCH_ACCEPT, AP_MEDIA_TYPE] * 2


@pytest.mark.parametrize('response', [
    httpx.Response(200, json=DOCUMENT, headers={'Content-Type': AP_MEDIA_TYPE}),
    httpx.Response(200, content=b'{}'),                # no Content-Type
    httpx.Response(404, html=PAGE),                    # an error page is an answer
])
def test_any_other_answer_is_taken_at_once(app, db_session, http_mock, response):
    route = http_mock.get(URI).mock(return_value=response)

    assert get_request(URI, headers={'Accept': AP_FETCH_ACCEPT}).status_code == response.status_code
    assert get_request_capped(URI, 1000, headers={'Accept': AP_FETCH_ACCEPT})[0] == response.status_code
    assert len(route.calls) == 2


@pytest.mark.parametrize('headers', [None, {'Accept': 'text/html'}, {'Accept': AP_MEDIA_TYPE}])
def test_a_fetch_that_did_not_send_the_two_forms_is_not_repeated(app, db_session, http_mock, headers):
    route = http_mock.get(URI).mock(side_effect=lambda request: _page())

    get_request(URI, headers=dict(headers) if headers else None)
    get_request_capped(URI, 1000, headers=headers)

    assert len(route.calls) == 2


def test_a_signed_fetch_is_not_repeated(app, db_session, http_mock):
    """Accept is one of the signed headers, so sending another value under the same signature would be refused."""
    route = http_mock.get(URI).mock(side_effect=lambda request: _page())

    status, _body = signed_get_capped(URI, a_keypair()[0], 'https://test.piefed.local/actor#main-key', 1000)

    assert status == 200
    assert _accepts(route) == [AP_FETCH_ACCEPT]


def test_the_first_answer_stands_when_the_second_fetch_fails(app, db_session, http_mock):
    http_mock.get(URI).mock(side_effect=[_page(), httpx.ConnectError('down'), _page(), httpx.ConnectError('down')])

    assert get_request(URI, headers={'Accept': AP_FETCH_ACCEPT}).text == PAGE
    assert get_request_capped(URI, 1000, headers={'Accept': AP_FETCH_ACCEPT}) == (200, PAGE.encode())


def test_both_capped_fetches_share_one_deadline(app, db_session, http_mock, monkeypatch):
    """The wall-clock limit is the call's, not each attempt's: with none left there is no second fetch."""
    route = http_mock.get(URI).mock(side_effect=lambda request: _page())
    clock = iter([0.0] + [20.0] * 10)
    monkeypatch.setattr(utils.time, 'monotonic', lambda: next(clock))

    assert get_request_capped(URI, 1000, headers={'Accept': AP_FETCH_ACCEPT}, max_seconds=15) == (200, None)
    assert len(route.calls) == 1


def test_the_callers_headers_keep_the_accept_they_had(app, db_session, http_mock):
    http_mock.get(URI).mock(side_effect=_strict)
    headers = {'Accept': AP_FETCH_ACCEPT}

    get_request(URI, headers=headers)

    assert headers['Accept'] == AP_FETCH_ACCEPT
