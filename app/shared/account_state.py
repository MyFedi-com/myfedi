"""An admin's states short of a ban, and warnings, for the admin's edit page and the admin APIs.

- disabled (`User.login_disabled`): a local account may not sign in; its tokens and web session stop. Its content stays.
- silenced: "Ban posts" and "Ban comments" of the admin's edit page, both on (that page sets each by itself).
- sensitized (`User.sensitized`): posts it makes here, or that arrive from it, are marked NSFW.
- warnings (`AccountWarning`): what an admin did and why, shown to a local account with a notification.
A state is never changed on oneself or the first account. The caller checks that the actor administers the account,
or, for the silence, that they may silence it (app.shared.site_moderation).
"""
from flask_babel import _

from app.extensions import db
from app.constants import NOTIF_MODERATION
from app.models import AccountWarning, Notification, User
from app.utils import add_to_modlog

ACTIONS = ('none', 'disable', 'sensitive', 'silence', 'suspend')
WARNING_TEXT_MAX = 5000


class StateRefused(Exception):
    """Why the state cannot change, worded for the person asking."""


def is_silenced(person: User) -> bool:
    """Whether an admin has banned both the account's posts and its comments."""
    return bool(person.ban_posts and person.ban_comments)


def refusal(actor: User, person: User) -> str | None:
    """Why `actor` may not change `person`'s state, or None: oneself, and the first account, are never changed."""
    if person.id == actor.id:
        return _('You cannot do this to your own account')
    if person.id == 1:
        return _('The first account cannot be changed this way')
    return None


def _logged(actor: User, person: User, action: str) -> None:
    """The modlog entry for `action` on `person`."""
    add_to_modlog(action, actor=actor, target_user=person, link_text=person.display_name(), link=person.link())


def set_login_disabled(actor: User, person: User, disabled: bool) -> None:
    """Disable or enable `person`'s sign-in. Only a local account has one."""
    why = refusal(actor, person)
    if why is None and not person.is_local():
        why = _('Only an account of this site signs in here')
    if why is not None:
        raise StateRefused(why)
    if bool(person.login_disabled) != disabled:
        person.login_disabled = disabled
        db.session.commit()
        _logged(actor, person, 'disable_user' if disabled else 'enable_user')


def set_silenced(actor: User, person: User, silenced: bool) -> None:
    """Silence (ban posts and comments) or lift it."""
    why = refusal(actor, person)
    if why is not None:
        raise StateRefused(why)
    if bool(person.ban_posts) != silenced or bool(person.ban_comments) != silenced:
        person.ban_posts = silenced
        person.ban_comments = silenced
        db.session.commit()
        _logged(actor, person, 'silence_user' if silenced else 'unsilence_user')


def set_sensitized(actor: User, person: User, sensitized: bool) -> None:
    """Mark everything `person` posts sensitive from now on, or stop."""
    why = refusal(actor, person)
    if why is not None:
        raise StateRefused(why)
    if bool(person.sensitized) != sensitized:
        person.sensitized = sensitized
        db.session.commit()
        _logged(actor, person, 'sensitize_user' if sensitized else 'unsensitize_user')


def warn(actor: User, person: User, action: str, text: str, report_id: int | None = None) -> AccountWarning:
    """Record `action` taken on `person`, with `text`, and tell a local account. A warning alone (`none`) needs words;
    a remote account is never told (no warning federates), so a warning alone is refused for one."""
    text = (text or '').strip()[:WARNING_TEXT_MAX]
    if action not in ACTIONS:
        raise StateRefused(_('No such action'))
    if action == 'none':
        why = refusal(actor, person)
        if why is None and not text:
            why = _('A warning needs words')
        if why is None and not person.is_local():
            why = _('A warning reaches only an account of this site')
        if why is not None:
            raise StateRefused(why)
    warning = AccountWarning(target_user_id=person.id, account_id=actor.id, action=action, text=text,
                             report_id=report_id)
    db.session.add(warning)
    if person.is_local():
        db.session.add(Notification(title=_('A moderator acted on your account'), url='/user/warnings',
                                    user_id=person.id, author_id=actor.id, notif_type=NOTIF_MODERATION,
                                    subtype='account_warning'))
        person.unread_notifications = (person.unread_notifications or 0) + 1
    db.session.commit()
    if action == 'none':
        _logged(actor, person, 'warn_user')
    return warning


def warnings_of(person: User):
    """`person`'s warnings, newest first."""
    return AccountWarning.query.filter_by(target_user_id=person.id).order_by(AccountWarning.id.desc())
