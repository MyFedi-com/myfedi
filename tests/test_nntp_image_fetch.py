"""The NNTP server fetches a post's image through get_request, so the SSRF guard and the pinned httpx client
(app/pinned_http.py) apply to it: the image's URL is a peer's string and may name a private address.
"""
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from app.nntp.server import PieFedNNTPServer
from app.capped_fetch import FETCH_MAX_BYTES


def a_post(image_url):
    """An image post whose picture is at this URL."""
    image = SimpleNamespace(source_url=image_url, medium_url=lambda: image_url)
    return SimpleNamespace(id=7, url=None, type=3, image=image, body='words')


def build(post):
    """(body, headers) of the article for the post."""
    return PieFedNNTPServer._build_image_body(None, post)


def test_the_image_is_attached(app, http_mock):
    http_mock.get('https://cdn.example/a.png').mock(
        return_value=httpx.Response(200, content=b'PNGDATA', headers={'Content-Type': 'image/png'}))
    with app.app_context():
        body, headers = build(a_post('https://cdn.example/a.png'))
    assert 'Content-Type: image/png' in body
    assert 'filename="image.png"' in body
    assert 'UE5HREFUQQ==' in body          # base64 of PNGDATA
    assert headers['MIME-Version'] == '1.0'


def test_an_image_over_the_default_cap_is_attached(app, http_mock):
    """A photo easily passes get_request's default cap, so this fetch takes the cap for images (MEDIA_MAX_BYTES)."""
    http_mock.get('https://cdn.example/a.png').mock(return_value=httpx.Response(
        200, content=b'P' * (FETCH_MAX_BYTES + 1), headers={'Content-Type': 'image/png'}))
    with app.app_context():
        body, headers = build(a_post('https://cdn.example/a.png'))
    assert 'filename="image.png"' in body


def test_a_private_address_is_not_fetched(app, monkeypatch):
    monkeypatch.setattr(app, 'debug', False)
    with app.app_context(), \
            patch('urllib.request.urlopen') as urlopen:
        body, _ = build(a_post('http://127.0.0.1/a.png'))
    assert not urlopen.called
    assert 'Content-Disposition' not in body
    assert 'words' in body


def test_a_response_that_is_not_ok_attaches_nothing(app, http_mock):
    http_mock.get('https://cdn.example/a.png').mock(return_value=httpx.Response(404))
    with app.app_context():
        body, _ = build(a_post('https://cdn.example/a.png'))
    assert 'Content-Disposition' not in body
