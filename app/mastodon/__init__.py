"""Mastodon's client API, for Mastodon and Pixelfed apps, served beside the alpha API over the same shared functions.
app.mastodon.api imports every route module. Design: docs/superpowers/specs/2026-11-07-mastodon-client-api-design.md."""
from flask import Blueprint

bp = Blueprint('mastodon', __name__)
