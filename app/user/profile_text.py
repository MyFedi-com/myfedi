"""A person's display name and bio as the Mastodon, Pixelfed, PeerTube and ActivityPub client APIs set them, and whether
search engines may index them, which the settings page sets here too."""
import app.api.alpha.views as alpha_views
from sqlalchemy import text

from app.extensions import cache, db
from app.federation_urls import owner_base
from app.models import User
from app.utils import markdown_to_html, piefed_markdown_to_lemmy_markdown, user_pronouns


def set_profile_text(user: User, display_name: str | None, note: str | None) -> None:
    """Set `user`'s display name and bio, as the profile page does, and commit. None leaves a field as it was; an empty
    name clears it.
    """
    if display_name is not None:
        user.title = display_name or None
    if note is not None:
        user.about = piefed_markdown_to_lemmy_markdown(note, owner_base(user))
        user.about_html = markdown_to_html(note, link_base=owner_base(user))
    db.session.commit()
    cache.delete_memoized(user_pronouns)
    cache.delete_memoized(alpha_views.user_view)


def set_indexable(user: User, indexable: bool) -> None:
    """Whether search engines may index `user`'s profile and posts (the settings page's and update_credentials'
    `indexable`): a change is carried to every post of theirs, which keeps its own copy. Committed by the caller."""
    if indexable != user.indexable:
        db.session.execute(text('UPDATE "post" set indexable = :indexable WHERE user_id = :user_id'),
                           {'user_id': user.id, 'indexable': indexable})
    user.indexable = indexable
