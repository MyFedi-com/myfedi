"""The Mastodon client API's blueprint with every route module registered on it, for app/__init__ to register. Kept
apart from the package's __init__, so a module that needs only a helper of the package (app.activitypub.routes reads
app.mastodon.instance) does not load every route, and through them the read layer, part way through its own import. It
also imports the modules whose listeners push notifications and feed the streaming server."""
import app.push_delivery  # noqa: F401  registers the listeners that push each new notification
import app.mastodon.streaming.publish  # noqa: F401  registers the listeners that tell the streaming server
from app.mastodon import bp
from app.mastodon import about, absent, accounts, admin, admin_metrics, actions, chats, compose, direct, discover, extras, filters, grouped, \
    media, notifications, people, pixelfed, pixelfed_admin, pixelfed_direct, pixelfed_more, pixelfed_own, pixelfed_signup, polls, \
    push, relations, reports, routes, saved, scheduled, search, status_extras, stories, timelines, trends  # noqa: F401  each registers its routes on bp

__all__ = ['bp']
