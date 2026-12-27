"""gpodder's blueprint with every route module registered on it, for app/__init__ to register (as app.lemmy.api)."""
from app.gpodder import bp
from app.gpodder import auth, episodes, sync  # noqa: F401

__all__ = ['bp']
