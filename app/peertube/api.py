"""PeerTube's blueprint with every route module registered on it, for app/__init__ to register (as app.mastodon.api)."""
from app.peertube import bp
from app.peertube import absent, abuses, actions, admin, actors, auth, blocklist, channels, creator, history, links, me, \
    notifications, personal, player, signup, subscriptions, upload, videos  # noqa: F401

__all__ = ['bp']
