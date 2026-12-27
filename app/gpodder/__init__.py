"""gpodder.net's sync API, /api/2, for podcast apps: a person's devices, podcast subscriptions and episode actions, kept
in step across their apps. Design: docs/superpowers/specs/2026-11-12-gpodder-sync-design.md."""
from flask import Blueprint

bp = Blueprint('gpodder', __name__)
