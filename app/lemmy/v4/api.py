"""Lemmy 1.0's blueprint with every route module imported, so that each has registered its routes on it. app/__init__
registers it through app.lemmy.api."""
from app.lemmy.v4 import bp
from app.lemmy.v4 import account, admin, comments, communities, errors, images, inbox, moderation, multi, persons, \
    posts, site  # noqa: F401

__all__ = ['bp']
