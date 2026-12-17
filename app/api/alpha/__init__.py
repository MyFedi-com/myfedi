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
    """webargs' parser, except that a JSON body nested too deeply to decode is refused like any other invalid JSON,
    and a query string that is not UTF-8 is refused too.

    json.loads raises RecursionError for one, and webargs turns only JSONDecodeError and UnicodeDecodeError into its
    400 "Invalid JSON body.", so the RecursionError reached shared_error_handler and was answered as an internal error,
    a 500 -- for a body anyone can send before any login check, since arguments are parsed before the view runs.
    """

    def _raw_load_json(self, req):
        try:
            return super()._raw_load_json(req)
        except RecursionError as error:
            return self._handle_invalid_json_error(error, req)

    def load_querystring(self, req, schema):
        # Werkzeug decodes the raw query string as strict UTF-8 when request.args is first read, which for a GET
        # listing is here: a raw byte such as 0xD1 in the URL raised UnicodeDecodeError, answered as a 500.
        try:
            return super().load_querystring(req, schema)
        except UnicodeDecodeError as error:
            abort(400, exc=error, messages={"query": ["Invalid query string."]})


class ApiBlueprint(SmorestBlueprint):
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


# Login/token failure messages clients are expected to match on: too routine even for the info log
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
        # flask_smorest's abort() stashes the reason it was given in `e.data`,
        # and `str(e)` is Werkzeug's generic description instead. Without this
        # branch, every deliberate refusal in app/api/alpha/routes.py -- all
        # 117 of them, including "alpha api is not enabled" -- reached the
        # caller as "400 Bad Request: The browser (or proxy) sent a request
        # that this server could not understand", for a request the server
        # understood perfectly and refused on purpose.
        response = {"code": e.code, "message": e.data['message'], "status": e.name}
        return jsonify(response), e.code
    else:
        # D1390, D895. `str(e)` is the API's error contract only for the
        # deliberate refusals: the bare `Exception('incorrect_login')`,
        # `Exception('access_denied')` and the like throughout app/shared and
        # app/api/alpha/utils, PostReply.new's PostReplyValidationError, and
        # validation and HTTP errors. Anything else is an internal error whose
        # `str()` may name a table, a column, the full SQL statement and its
        # bound parameters, or a path -- a SQLAlchemyError measurably did. It is
        # logged and sent to Sentry; the caller gets a generic 500.
        if type(e) is Exception or isinstance(e, (PostReplyValidationError, ValidationError, HTTPException)):
            # D537: a refusal is routine and caller-driven, so info, not a stack trace and a Sentry event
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
