"""How an answer of Lemmy 1.0's API is sent: as JSON, with every None left out, as Lemmy's server leaves out what it has
no value for."""
from flask import jsonify

from app.lemmy.v4.shapes import clean


def answer(data):
    """Sends `data` as JSON without its None values. Every v4 route answers through this or `success`, except errors and
    the site document."""
    return jsonify(clean(data))


def success():
    """SuccessResponse, for a write that was done."""
    return jsonify(success=True)
