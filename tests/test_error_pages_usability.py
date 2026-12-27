"""The 404 and 429 pages tell a person what happened and what to do next: the site's layout and ways back on a mistyped
url, and how long to wait on a rate limit.
"""
import logging
from unittest.mock import PropertyMock, patch

import pytest
from werkzeug.exceptions import TooManyRequests

from app import db, limiter
from app.errors.handlers import _retry_after, rate_limited_429
from app.models import Site
from tests.factories import make_instance, make_user

pytestmark = pytest.mark.usefixtures('site')


def _seed():
    """An open instance with its first user."""
    instance = make_instance('test.piefed.local', software='piefed')
    make_user(instance, 'burnseat', local=True)
    site = db.session.get(Site, 1)
    site.private_instance = False
    db.session.commit()


def _web_429(app, retry_after=None, path='/auth/login'):
    """Answer a request to `path` with the 429 handler, with or without a Retry-After on the error."""
    error = TooManyRequests()
    if retry_after is not None:
        error.retry_after = retry_after
    with app.test_request_context(path):
        response, status = rate_limited_429(error)
        response.status_code = status
        return response


def test_a_mistyped_page_url_gets_the_site_layout_and_ways_back(app, db_session):
    _seed()

    response = app.test_client().get('/no/such/page')

    assert response.status_code == 404
    body = response.get_data(as_text=True)
    assert '<h1 class="card-title h3">Page not found</h1>' in body
    assert 'Oops, something is broken!' in body
    assert 'class="go_back"' in body
    assert 'href="/search"' in body
    assert '<nav' in body, 'the page carries the site navigation'


@pytest.mark.parametrize('path', ['/static/nosuch.txt', '/nosuch.png', '/admin/nosuch'])
def test_an_asset_path_keeps_the_bare_page(app, db_session, path):
    """A missing asset must cost no queries for the navigation."""
    _seed()

    response = app.test_client().get(path)

    assert response.status_code == 404
    body = response.get_data(as_text=True)
    assert 'Oops, something is broken!' in body
    assert 'Page not found' not in body
    assert '<nav' not in body


@pytest.mark.parametrize('seconds, words', [
    (1, 'Please wait 1 second, then try again.'),
    (59, 'Please wait 59 seconds, then try again.'),
    (60, 'Please wait 1 minute, then try again.'),
    (61, 'Please wait 2 minutes, then try again.'),
    (600, 'Please wait 10 minutes, then try again.'),
])
def test_the_page_says_how_long_to_wait(app, seconds, words):
    response = _web_429(app, retry_after=seconds)

    assert response.status_code == 429
    assert response.mimetype == 'text/html'
    body = response.get_data(as_text=True)
    assert words in body
    assert '<h1>Too many requests</h1>' in body
    assert response.headers['Retry-After'] == str(seconds)


def test_with_no_known_wait_the_page_still_gives_advice(app):
    with patch.object(type(limiter), 'current_limit', new_callable=PropertyMock, return_value=None):
        response = _web_429(app)

    body = response.get_data(as_text=True)
    assert 'Please wait a few minutes, then try again.' in body
    assert 'Retry-After' not in response.headers


def test_the_page_is_a_whole_document_in_the_request_language(app):
    with app.test_request_context('/auth/login', headers={'Accept-Language': 'fr'}):
        response, _ = rate_limited_429(TooManyRequests())
    body = response.get_data(as_text=True)
    assert body.lstrip().startswith('<!doctype html>')
    assert '<html lang="fr">' in body
    assert 'href="/"' in body


def test_the_page_uses_the_breached_limit_when_the_error_has_no_header(app):
    class Breached:
        breached = True
        reset_at = 10_000.0

    with patch.object(type(limiter), 'current_limit', new_callable=PropertyMock, return_value=Breached()), \
            patch('app.errors.handlers.time.time', return_value=10_000.0 - 125.2):
        response = _web_429(app)

    assert 'Please wait 3 minutes, then try again.' in response.get_data(as_text=True)
    assert response.headers['Retry-After'] == '126'


def _error_with_header(value):
    """A 429 whose own Retry-After header is `value`."""
    error = TooManyRequests()
    error.get_headers = lambda *a, **k: [('Content-Type', 'text/html'), ('Retry-After', value)]
    return error


def test_a_numeric_header_wins(app):
    with app.test_request_context('/'):
        assert _retry_after(_error_with_header('42')) == 42


def test_a_zero_header_is_raised_to_one_second(app):
    with app.test_request_context('/'):
        assert _retry_after(_error_with_header('0')) == 1


def test_an_http_date_header_falls_back_to_the_limit_window(app):
    class Breached:
        breached = True
        reset_at = 500.0

    with app.test_request_context('/'), \
            patch.object(type(limiter), 'current_limit', new_callable=PropertyMock, return_value=Breached()), \
            patch('app.errors.handlers.time.time', return_value=499.5):
        assert _retry_after(_error_with_header('Wed, 21 Oct 2015 07:28:00 GMT')) == 1


def test_a_limit_not_breached_gives_no_wait(app):
    class Fine:
        breached = False
        reset_at = 500.0

    with app.test_request_context('/'), \
            patch.object(type(limiter), 'current_limit', new_callable=PropertyMock, return_value=Fine()):
        assert _retry_after(TooManyRequests()) is None


def test_a_storage_failure_gives_no_wait_and_logs(app, caplog):
    class Broken:
        breached = True

        @property
        def reset_at(self):
            raise ConnectionError('redis is down')

    with app.test_request_context('/'), \
            patch.object(type(limiter), 'current_limit', new_callable=PropertyMock, return_value=Broken()), \
            caplog.at_level(logging.WARNING):
        assert _retry_after(TooManyRequests()) is None
    assert 'No Retry-After on a 429' in caplog.text


def test_a_404_raised_by_a_view_keeps_the_bare_page(app, db_session):
    """A name nobody holds and a hidden one must answer byte for byte alike (app/hidden_routes.py), and the layout
    carries per-request nonces, so only a path that matched no route gets it."""
    _seed()
    client = app.test_client()

    first = client.get('/u/nobodyhere')
    second = client.get('/u/nobodyhere')

    assert first.status_code == 404
    assert 'Page not found' not in first.get_data(as_text=True)
    assert first.data == second.data


def test_an_unmatched_path_without_a_site_keeps_the_bare_page(app, db_session):
    """The layout needs g.site, and a request can fail before it is set."""
    from app.errors.handlers import not_found_error
    _seed()

    with app.test_request_context('/no/such/page'):
        body, status = not_found_error(None)

    assert status == 404
    assert 'Oops, something is broken!' in body
    assert 'Page not found' not in body
