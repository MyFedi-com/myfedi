"""Reading a token set from a request body: the token set API's and a preview's live patches. Its own module, so
app.tokens.preview need not import the API, which imports the routes."""
from __future__ import annotations

import json

from flask import jsonify, request

from app.tokens.validate import MAX_BYTES


def _body():
    """The request's JSON object, at most MAX_BYTES; a 422 answer otherwise."""
    raw = request.get_data(cache=False)
    if len(raw) > MAX_BYTES:
        return None, _failed([f'a token set is at most {MAX_BYTES // 1024} KB'])
    try:
        data = json.loads(raw or b'null')
    except (ValueError, RecursionError):
        return None, _failed(['not JSON'])
    return data, None


def _failed(failures: list[str]):
    """The 422 answer that names each failure."""
    return jsonify({'failures': failures}), 422
