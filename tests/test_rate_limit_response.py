"""A rate-limited request under /api/ is answered in the API's JSON error shape; web pages keep the HTML page."""
import json
import logging
from unittest.mock import PropertyMock, patch

from werkzeug.exceptions import TooManyRequests

from app import limiter
from app.errors.handlers import rate_limited_429


def _limited(app, path, retry_after=None):
    """The error handler's response to a 429 on `path`."""
    error = TooManyRequests('3 per 1 minute')
    if retry_after:
        error.retry_after = retry_after
    with app.test_request_context(path):
        response, status = rate_limited_429(error)
        return app.make_response((response, status))


def test_api_429_is_json_in_the_api_error_shape(app):
    response = _limited(app, '/api/alpha/post/list')
    assert response.status_code == 429
    assert response.mimetype == 'application/json'
    assert json.loads(response.get_data()) == {'code': 429, 'message': '3 per 1 minute',
                                                'status': 'Bad Request'}


def test_api_429_keeps_retry_after(app):
    response = _limited(app, '/api/alpha/post/list', retry_after=42)
    assert response.headers['Retry-After'] == '42'


def test_web_429_stays_html(app):
    response = _limited(app, '/auth/login')
    assert response.status_code == 429
    assert response.mimetype == 'text/html'


def test_api_429_message_comes_from_abort_data(app):
    """flask_smorest's abort() keeps the reason in `data`, as the onion login delay does."""
    error = TooManyRequests('generic')
    error.data = {'message': 'try again in 4 seconds.'}
    with app.test_request_context('/api/alpha/user/login'):
        response, _ = rate_limited_429(error)
        assert response.get_json()['message'] == 'try again in 4 seconds.'


def test_api_429_survives_a_limiter_storage_failure(app, caplog):
    """Retry-After is read from the limiter's storage. If that fails, the client still gets its 429."""
    class Broken:
        breached = True

        @property
        def reset_at(self):
            raise ConnectionError('redis is down')

    with patch.object(type(limiter), 'current_limit', new_callable=PropertyMock, return_value=Broken()):
        with caplog.at_level(logging.WARNING):
            response = _limited(app, '/api/alpha/post/list')
    assert response.status_code == 429
    assert response.is_json
    assert 'Retry-After' not in response.headers
    assert 'Retry-After' in caplog.text
