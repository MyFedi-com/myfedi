"""Lemmy's REST API, /api/v3, for apps such as Jerboa: an adapter over /api/alpha's handlers and the web's shared code.
Design: docs/superpowers/specs/2026-11-10-lemmy-v3-design.md."""
from flask import Blueprint

bp = Blueprint('lemmy', __name__)
