"""A person's avatar and banner, replaced by an upload or removed, for the web profile page and the Mastodon, Pixelfed,
PeerTube and ActivityPub client APIs."""
from app.extensions import cache, db
from app.community.util import save_banner_file, save_icon_file
from app.models import File, User


def _replace(user: User, saved: File | None, column: str) -> bool:
    """`user`'s `column` file becomes `saved`, the old one removed once the new one is in. False when nothing was
    saved."""
    if not saved:
        return False
    old_id = getattr(user, f'{column}_id')
    setattr(user, column, saved)
    old = db.session.get(File, old_id) if old_id else None
    if old is not None:
        db.session.delete(old)
    db.session.commit()
    if old is not None:
        old.delete_from_disk()
    return True


def replace_avatar(user: User, upload) -> bool:
    """`upload` (a FileStorage with a filename) as `user`'s avatar; a 400 for one that is not an image."""
    return _replace(user, save_icon_file(upload, 'users'), 'avatar')


def replace_cover(user: User, upload) -> bool:
    """`upload` as `user`'s banner; a 400 for one that is not an image."""
    saved = save_banner_file(upload, 'users')
    if saved:
        cache.delete_memoized(User.cover_image, user)
    return _replace(user, saved, 'cover')


def remove_avatar_of(user: User) -> None:
    """`user`'s avatar removed, file and all (the profile page's remove, and a Mastodon app's DELETE profile/avatar)."""
    if user.avatar_id:
        user.avatar.delete_from_disk()
        file = db.session.get(File, user.avatar_id)
        file.delete_from_disk()
        user.avatar_id = None
        db.session.delete(file)
        db.session.commit()


def remove_cover_of(user: User) -> None:
    """`user`'s banner removed, file and all."""
    if user.cover_id:
        user.cover.delete_from_disk()
        file = db.session.get(File, user.cover_id)
        file.delete_from_disk()
        user.cover_id = None
        db.session.delete(file)
        db.session.commit()
        cache.delete_memoized(User.cover_image, user)
