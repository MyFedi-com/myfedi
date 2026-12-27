from flask import Blueprint, current_app, jsonify
from flask_smorest import Blueprint as SmorestBlueprint
from flask_limiter import RateLimitExceeded
from marshmallow import ValidationError
from sqlalchemy.orm.exc import NoResultFound
import sentry_sdk
from webargs.flaskparser import FlaskParser, abort
from werkzeug.exceptions import HTTPException, UnprocessableEntity

from app.models import PostReplyValidationError
from app.utils import ApiAuthError



class ApiArgumentsParser(FlaskParser):
    """webargs' parser, except that a JSON body nested too deeply to decode, and a query string that is not UTF-8, are
    each refused with a 400 like any other invalid input.

    json.loads raises RecursionError for such a body, which webargs does not handle: anyone could cause a 500, since
    arguments are parsed before the view checks the login.
    """

    def _raw_load_json(self, req):
        """The JSON body, or a 400 when it is nested too deeply to decode."""
        try:
            return super()._raw_load_json(req)
        except RecursionError as error:
            return self._handle_invalid_json_error(error, req)

    def load_querystring(self, req, schema):
        """The query string's arguments, or a 400 when it is not UTF-8."""
        # Werkzeug decodes the raw query string as strict UTF-8 when request.args is first read, which for a GET listing
        # is here: a raw byte such as 0xD1 in the URL raises UnicodeDecodeError
        try:
            return super().load_querystring(req, schema)
        except UnicodeDecodeError as error:
            abort(400, exc=error, messages={"query": ["Invalid query string."]})


class ApiBlueprint(SmorestBlueprint):
    """The base of the API's blueprints: flask-smorest's, reading arguments with ApiArgumentsParser."""

    ARGUMENTS_PARSER = ApiArgumentsParser()


# Non-documented routes in swagger UI
bp = Blueprint('api_alpha', __name__)

# Different blueprints to organize different api namespaces
site_bp = ApiBlueprint(
    "Site",
    __name__,
    url_prefix="/api/alpha",
    description="",
)

misc_bp = ApiBlueprint(
    "Misc",
    __name__,
    url_prefix="/api/alpha",
    description="",
)

comm_bp = ApiBlueprint(
    "Community",
    __name__,
    url_prefix="/api/alpha",
    description="",
)

feed_bp = ApiBlueprint(
    "Feed",
    __name__,
    url_prefix="/api/alpha",
    description="",
)

blocklist_bp = ApiBlueprint(
    "Blocklist",
    __name__,
    url_prefix="/api/alpha",
    description="Shared lists of accounts. Subscribing to a blocklist blocks everyone on it, including accounts added later.",
)

topic_bp = ApiBlueprint(
    "Topic",
    __name__,
    url_prefix="/api/alpha",
    description="",
)

user_bp = ApiBlueprint(
    "User",
    __name__,
    url_prefix="/api/alpha",
    description=""
)

reply_bp = ApiBlueprint(
    "Comment",
    __name__,
    url_prefix="/api/alpha",
    description=""
)

post_bp = ApiBlueprint(
    "Post",
    __name__,
    url_prefix="/api/alpha",
    description=""
)

private_message_bp = ApiBlueprint(
    "Private Message",
    __name__,
    url_prefix="/api/alpha",
    description=""
)

upload_bp = ApiBlueprint(
    "Upload",
    __name__,
    url_prefix="/api/alpha",
    description=""
)

admin_bp = ApiBlueprint(
    "Admin",
    __name__,
    url_prefix="/api/alpha",
    description=""
)


# Failures clients are expected to match on: too routine even for the info log
AUTH_ERROR_MESSAGES = ('incorrect_login', 'email_not_verified', 'registration_application_is_pending',
                       'registration_denied', 'site_ban', 'deleted', 'No object found.', 'instance_is_private')


def shared_error_handler(e):
    """Shared error handler for all API blueprints"""
    if isinstance(e, ApiAuthError):
        # missing/invalid/revoked token or unusable account: tell apps to sign in again
        response = {"code": 401, "message": str(e), "status": "Unauthorized"}
        return jsonify(response), 401
    elif isinstance(e, RateLimitExceeded):
        response = {"code": 429, "message": str(e), "status": "Bad Request"}
        return jsonify(response), 429
    elif isinstance(e, NoResultFound):
        response = {"code": 400, "message": str(e), "status": "Not found"}
        return jsonify(response), 400
    elif isinstance(e, BlockingIOError):
        response = {"code": 400, "message": str(e), "status": "Bad credentials"}
        return jsonify(response), 400
    elif isinstance(e, ValidationError):
        # Response schema validation failed - a server-side bug, worth reporting
        current_app.logger.exception("API response validation failed")
        if current_app.config['SENTRY_DSN']:
            sentry_sdk.capture_exception(e)
        response = {"code": 500, "message": "Response validation failed", "status": e.messages}
        return jsonify(response), 500
    elif isinstance(e, UnprocessableEntity):
        # Request validation failed - a client-side bug, not reported to Sentry
        response = {"code": 400, "message": "Validation failed", "status": e.data['messages']}
        return jsonify(response), 400
    elif isinstance(e, HTTPException) and isinstance(getattr(e, 'data', None), dict) \
            and 'message' in e.data:
        # flask_smorest's abort() puts its reason in `e.data`; `str(e)` is only Werkzeug's generic description.
        response = {"code": e.code, "message": e.data['message'], "status": e.name}
        return jsonify(response), e.code
    else:
        # `str(e)` is the API's error contract only for deliberate refusals: a bare `Exception('incorrect_login')` and
        # the like, new_reply's PostReplyValidationError, and validation and HTTP errors. Any other error's text may
        # hold SQL, its parameters or a path, so it is logged and the caller gets a generic 500.
        if type(e) is Exception or isinstance(e, (PostReplyValidationError, ValidationError, HTTPException)):
            # a refusal is routine and caller-driven, so info, not a stack trace and a Sentry event
            if str(e) not in AUTH_ERROR_MESSAGES:
                current_app.logger.info(f"API refusal: {e}")
            response = {"code": 400, "message": str(e), "status": "Bad Request"}
            return jsonify(response), 400
        current_app.logger.exception("API exception")
        if current_app.config['SENTRY_DSN']:
            sentry_sdk.capture_exception(e)
        response = {"code": 500, "message": "internal error", "status": "Internal Server Error"}
        return jsonify(response), 500


# Register the shared error handler for all blueprints
blueprints = [
    site_bp,
    misc_bp,
    comm_bp,
    feed_bp,
    blocklist_bp,
    topic_bp,
    user_bp,
    reply_bp,
    post_bp,
    private_message_bp,
    upload_bp,
    admin_bp,
]
for blueprint in blueprints:
    blueprint.errorhandler(Exception)(shared_error_handler)

from app.api.alpha import routes
