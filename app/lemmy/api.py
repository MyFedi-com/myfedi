"""Lemmy's blueprint with every route module imported, so that each has registered its routes on it. app/__init__
registers it, and Lemmy 1.0's /api/v4 blueprint with it."""
from app.lemmy import bp
from app.lemmy import account, actions, admin, comments, communities, errors, inbox, moderation, pictrs, posts, reads, \
    settings, site  # noqa: F401

from app.lemmy.v4.api import bp as v4_bp

__all__ = ['bp', 'v4_bp']
