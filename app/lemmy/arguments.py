"""What a Lemmy API request carries, read under the names alpha's handlers and schemas take. v3's and v4's routes both
use it."""
from flask import request
from marshmallow import EXCLUDE


def auth() -> str | None:
    """The Authorization header, in the form alpha's handlers take it; None for a request without a login."""
    return request.headers.get('Authorization')


def fields() -> dict:
    """The JSON body as given, its nulls left out (see `body`), for a request no alpha schema loads whole."""
    raw = request.get_json(silent=True)
    return {name: value for name, value in raw.items() if value is not None} if isinstance(raw, dict) else {}


def body(schema, renamed: dict | None = None) -> dict:
    """The JSON body under alpha's names, loaded by alpha's schema for the same request. Jerboa's library sends every
    optional field it was not given as null (kotlinx's explicitNulls), which in Lemmy means not given: so a null is
    left out, rather than refused where alpha's schema takes no null or taken as "clear this" where it does."""
    raw = fields()
    for lemmy, alpha in (renamed or {}).items():
        if lemmy in raw:
            raw[alpha] = raw.pop(lemmy)
    return schema().load(raw, unknown=EXCLUDE)


def query(names: tuple) -> dict:
    """`names` of the query string that were given a value: Lemmy's library sends none it was not given, and an empty
    one means the same."""
    return {name: request.args[name] for name in names if request.args.get(name) not in (None, '')}
