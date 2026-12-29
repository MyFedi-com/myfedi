from flask import Blueprint, current_app

bp = Blueprint('user', __name__)

from app.user import routes, passkeys, referrals, sidebar_routes, connections, feedback, favourite_emoji, feed_level_routes, \
    site_moderation_routes

site_moderation_routes.register(bp)
