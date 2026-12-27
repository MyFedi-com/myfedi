from flask import flash
from flask_babel import _
from flask_login import current_user

from app.extensions import cache, db
from app.constants import *
from app.models import Emoji, InstanceBlock
from app.utils import authorise_api_user, blocked_or_banned_instances, blocked_instances, forget_emoji


def block_remote_instance(instance_id, src, auth=None):
    user = authorise_api_user(auth, 'model') if src == SRC_API else current_user
    user_id = user.id

    # The local instance is the viewer's home domain's: a sister domain's row is blockable like any other
    if user.instance_id is None or instance_id == user.instance_id:
        msg = 'You cannot block the local instance.'
        if src == SRC_API:
            raise Exception(msg)
        else:
            flash(_(msg), 'error')
            return

    existing = db.session.query(InstanceBlock).filter_by(user_id=user_id, instance_id=instance_id).first()
    if not existing:
        db.session.add(InstanceBlock(user_id=user_id, instance_id=instance_id))
        db.session.commit()

        cache.delete_memoized(blocked_or_banned_instances, user_id)
        cache.delete_memoized(blocked_instances, user_id)

    if src == SRC_API:
        return user_id
    else:
        return  # let calling function handle confirmation flash message and redirect


def unblock_remote_instance(instance_id, src, auth=None):
    user_id = authorise_api_user(auth) if src == SRC_API else current_user.id

    existing = db.session.query(InstanceBlock).filter_by(user_id=user_id, instance_id=instance_id).first()
    if existing:
        db.session.delete(existing)
        db.session.commit()

        cache.delete_memoized(blocked_or_banned_instances, user_id)
        cache.delete_memoized(blocked_instances, user_id)

    if src == SRC_API:
        return user_id
    else:
        return  # let calling function handle confirmation flash message and redirect


def save_emoji(emoji, token: str, url: str | None, category: str, aliases: str | None):
    """Store `emoji` (a new one when None) with these values, as the admin emoji page and Lemmy's custom_emoji do
    (both check them first: EmojiForm's lengths), and forget the memoised replacements. The emoji."""
    if emoji is None:
        emoji = Emoji(instance_id=1)
        db.session.add(emoji)
    emoji.token, emoji.url, emoji.category, emoji.aliases = token, url, category, aliases
    db.session.commit()
    forget_emoji()
    return emoji


def delete_emoji(emoji) -> None:
    """Delete a custom emoji and forget the memoised replacements."""
    db.session.delete(emoji)
    db.session.commit()
    forget_emoji()
