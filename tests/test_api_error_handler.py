"""`shared_error_handler` (app/api/alpha/__init__.py), which answers every uncaught exception in the alpha API.

The text of a deliberate refusal, a bare `Exception('...')`, a `PostReplyValidationError` or an HTTP error, is the API's
answer and goes to the caller. Some types have an answer of their own, such as a 401 for a bad token and a 429 for a
rate limit. Any other exception is an internal error: its text may hold SQL, parameters or a path, so it is logged and
the caller gets a generic 500.
"""
import pytest
from flask import current_app
from marshmallow import ValidationError
from unittest.mock import patch

from sqlalchemy.exc import DataError, IntegrityError, SQLAlchemyError
from sqlalchemy.orm.exc import NoResultFound
from werkzeug.exceptions import BadRequest, UnprocessableEntity

from tests.factories import make_site
from app.api.alpha import shared_error_handler


def handled(app, exception):
    with app.test_request_context('/api/alpha/post/list'):
        response, code = shared_error_handler(exception)
        return code, response.get_json()


def a_db_error():
    """A DataError like the real one: SQLAlchemy itself puts the statement and the parameters into `str(e)`."""
    return DataError('INSERT INTO "user" (user_name, banned) VALUES (%(n)s, %(b)s)',
                     {'n': 'yyy', 'b': 'not-a-bool'},
                     Exception('invalid input syntax for type boolean'))


class TestADatabaseError:
    def test_the_caller_is_told_nothing_about_the_query(self, app):
        code, body = handled(app, a_db_error())

        assert code == 500
        assert body['message'] == 'internal error'

    def test_the_statement_and_parameters_do_not_cross_the_wire(self, app):
        """Checked on the whole body, so that no other field may carry it either."""
        import json

        code, body = handled(app, a_db_error())
        serialised = json.dumps(body)

        assert 'INSERT INTO' not in serialised
        assert 'user_name' not in serialised
        assert 'not-a-bool' not in serialised
        assert 'SQL' not in serialised
        assert 'parameters' not in serialised

    @pytest.mark.parametrize('exception', [
        DataError('SELECT secret FROM "user"', {}, Exception('boom')),
        IntegrityError('INSERT INTO "user" (email) VALUES (%(e)s)', {},
                       Exception('duplicate key')),
        SQLAlchemyError('a bare sqlalchemy error'),
    ])
    def test_every_sqlalchemy_error_is_generic(self, app, exception):
        code, body = handled(app, exception)

        assert code == 500
        assert body['message'] == 'internal error'

    def test_it_is_still_logged_and_reported(self, app):
        """The detail that the caller doesn't get must still be found somewhere."""
        with patch.object(current_app.logger, 'exception') as logged:
            handled(app, a_db_error())

        assert logged.called


class TestTheDeliberateRefusals:
    """Refusals raised on purpose, whose text is the API's answer."""

    @pytest.mark.parametrize('message', [
        'incorrect_login', 'access_denied', 'banned_from_community',
        'not implemented', 'is_instance_feed requires an admin account',
        'You cannot leave your own feed', 'community_not_found',
    ])
    def test_the_message_reaches_the_caller(self, app, message):
        code, body = handled(app, Exception(message))

        assert code == 400
        assert body['message'] == message

    @pytest.mark.parametrize('message', ['incorrect_login', 'No object found.'])
    def test_the_two_quiet_ones_are_not_logged(self, app, message):
        """These two are too common to be worth a log entry, which other refusals get at info."""
        with patch.object(current_app.logger, 'info') as info, \
                patch.object(current_app.logger, 'exception') as stack_trace:
            handled(app, Exception(message))

        assert not info.called
        assert not stack_trace.called

    @pytest.mark.parametrize('refusal', [
        Exception('access_denied'), Exception('Does not have permission'),
    ])
    def test_a_refusal_is_logged_at_info_without_sentry(self, app, monkeypatch, refusal):
        """Any caller can cause one at will, so it must not fill the log with stack traces."""
        monkeypatch.setitem(app.config, 'SENTRY_DSN', 'https://key@sentry.example/1')
        with patch.object(current_app.logger, 'exception') as stack_trace, \
                patch.object(current_app.logger, 'info') as info, \
                patch('app.api.alpha.sentry_sdk.capture_exception') as sentry:
            code, body = handled(app, refusal)

        assert (code, body['message']) == (400, str(refusal))
        assert info.called
        assert not stack_trace.called
        assert not sentry.called

    def test_a_post_reply_refusal_reaches_the_caller(self, app):
        """`new_reply` has its own exception type, whose text is written for the user."""
        from app.models import PostReplyValidationError

        code, body = handled(app, PostReplyValidationError('Comments are disabled on this post'))

        assert code == 400
        assert body['message'] == 'Comments are disabled on this post'

    def test_a_plain_http_exception_keeps_its_text(self, app):
        from werkzeug.exceptions import NotFound

        code, body = handled(app, NotFound())

        assert code == 400
        assert body['message'] == str(NotFound())


class TestAnInternalError:
    """Anything that is not a deliberate refusal."""

    @pytest.mark.parametrize('exception', [
        ValueError("invalid literal for int() with base 10: 'abc'"),
        RuntimeError('relation "user_role" does not exist'),
        KeyError('secret_column'),
        AttributeError("'NoneType' object has no attribute 'ap_id'"),
    ])
    def test_the_caller_gets_a_generic_500(self, app, exception):
        code, body = handled(app, exception)

        assert code == 500
        assert body == {'code': 500, 'message': 'internal error',
                        'status': 'Internal Server Error'}

    def test_it_is_logged_in_full(self, app):
        with patch.object(current_app.logger, 'exception') as logged:
            handled(app, RuntimeError('relation "user_role" does not exist'))

        assert logged.called


class TestTheEarlierBranches:
    """These are matched before the general rule and must stay so. `NoResultFound` is itself a `SQLAlchemyError`."""

    def test_no_result_found_keeps_its_own_status(self, app):
        code, body = handled(app, NoResultFound('No row was found'))

        assert code == 400
        assert body['status'] == 'Not found'
        assert body['message'] != 'internal error'

    def test_a_blocking_io_error_is_bad_credentials(self, app):
        code, body = handled(app, BlockingIOError('too many attempts'))

        assert code == 400
        assert body['status'] == 'Bad credentials'

    def test_a_validation_failure_says_so(self, app):
        error = UnprocessableEntity()
        error.data = {'messages': {'json': {'page': ['Not a valid integer.']}}}

        code, body = handled(app, error)

        assert code == 400
        assert body['message'] == 'Validation failed'
        assert body['status'] == {'json': {'page': ['Not a valid integer.']}}  # the fields, as data

    def test_a_response_that_fails_its_own_schema_is_a_500(self, app):
        """A marshmallow ValidationError that escapes a view means the response broke its own schema, which is a bug
        here.
        """
        code, body = handled(app, ValidationError({'next_page': ['Not a valid string.']}))

        assert code == 500
        assert body['message'] == 'Response validation failed'
        assert body['status'] == {'next_page': ['Not a valid string.']}

    def test_a_smorest_abort_keeps_its_reason(self, app):
        """flask_smorest's `abort()` puts the reason in `e.data`; without this branch the caller would get Werkzeug's
        generic description.
        """
        error = BadRequest()
        error.data = {'message': 'alpha api is not enabled'}

        code, body = handled(app, error)

        assert code == 400
        assert body['message'] == 'alpha api is not enabled'


class TestRateLimiting:
    def test_a_rate_limit_is_429(self, app):
        from flask_limiter import RateLimitExceeded

        class _Limit:
            error_message = None
            limit = '5 per 1 minute'

            def __str__(self):
                return self.limit

        code, body = handled(app, RateLimitExceeded(_Limit()))

        assert code == 429


class TestAJsonBodyTooDeepToDecode:
    """`json.loads` raises RecursionError for a body nested too deeply, which webargs does not turn into a 400 as it
    does other bad JSON. Arguments are parsed before any login check, so anyone could cause a 500 and a logged
    traceback.
    """

    @pytest.fixture(autouse=True)
    def a_public_site(self, db_session):
        make_site()  # without a row a private site is made, and the login gate answers first

    def test_it_is_refused_as_invalid_json(self, app, db_session):
        client = app.test_client()

        response = client.post('/api/alpha/post', data=b'[' * 100_000, content_type='application/json')

        assert response.status_code == 400
        assert response.get_json()['code'] == 400

    def test_a_merely_nested_body_still_reaches_the_schema(self, app, db_session):
        """Nesting that the decoder can handle is refused by the schema."""
        client = app.test_client()

        response = client.post('/api/alpha/post', data=b'[' * 100 + b']' * 100,
                               content_type='application/json')

        assert response.status_code == 400
        assert response.get_json()['message'] == 'Validation failed'


class TestAQueryStringThatIsNotUtf8:
    """Werkzeug decodes the query string as strict UTF-8, so a raw byte such as 0xD1 raises UnicodeDecodeError in the
    argument parser, before any login check.
    """

    @pytest.fixture(autouse=True)
    def a_public_site(self, db_session):
        make_site()  # without a row a private site is made, and the login gate answers first

    def test_it_is_refused_with_a_400(self, app, db_session):
        client = app.test_client()

        # A WSGI environ holds the raw query string as bytes decoded as Latin-1 (PEP 3333), so this is the byte 0xD1
        response = client.get('/api/alpha/user', environ_overrides={'QUERY_STRING': 'username=\xd1'})

        assert response.status_code == 400
        assert response.get_json()['code'] == 400

    def test_a_percent_encoded_byte_still_parses(self, app, db_session):
        """Werkzeug keeps an escape it can't decode as it was written."""
        client = app.test_client()

        with patch('app.api.alpha.routes.enable_api', return_value=True), \
                patch('app.api.alpha.routes.get_user', return_value={}) as view:
            client.get('/api/alpha/user?username=%D1')

        assert view.call_args.args[1]['username'] == '%D1'
