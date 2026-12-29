"""What somebody who runs one domain may do about its accounts, short of a ban: silence one, and report it to the site's
admins, who alone ban.

The silence is app.shared.account_state's, the same one the admins and the admin APIs set. What is here is who may use it
from a profile: a holder of `silence users` or `administer all users` for the account. A report to the admins is an
ordinary report on the account, escalated from the start, for a holder of the first who lacks the second and so has no
other way to reach them. Its reporter is told when it is closed (app.shared.report).
"""
from app.constants import REPORT_STATE_ESCALATED
from app.models import Post, Report, User
from app.permissions import may_act_on_user, user_access
from app.shared import account_state
from app.shared.user import file_user_report


def may_silence(actor: User, person: User) -> bool:
    """Whether `actor` may silence `person` and lift it. The profile page asks it before offering either."""
    return account_state.refusal(actor, person) is None and \
        any(may_act_on_user(actor, person, permission) for permission in ('silence users', 'administer all users'))


def silence(actor: User, person: User, words: str) -> bool:
    """Silence `person`, who is told, with `words` if there are any. False when they are silenced already. The caller
    has asked `may_silence`."""
    if account_state.is_silenced(person):
        return False
    account_state.set_silenced(actor, person, True)
    account_state.warn(actor, person, 'silence', words)
    return True


def lift_silence(actor: User, person: User) -> bool:
    """Lift the silence of `person`. False when there is none. The caller has asked `may_silence`.

    The refusal of comments marks it: approving a held post lifts the hold on posts and leaves the rest, and a hold on
    posts alone is how a new account waits for its first approval, which is not a silence to lift.
    """
    if not person.ban_comments:
        return False
    account_state.set_silenced(actor, person, False)
    return True


def may_report_to_admins(actor: User, person: User) -> bool:
    """Whether `actor` is offered a report on `person` to the site's admins: they may silence them, and are not
    themselves among those the report would go to."""
    return user_access('silence users', actor.id, on=person) and \
        not user_access('administer all users', actor.id, on=person) and may_silence(actor, person)


def report_to_admins(actor: User, person: User, reasons: str, words: str, about=None) -> Report:
    """Report `person` to those who hold `administer all users` for them, as already escalated, so it waits in the admin
    queue alone. `about` is the post or comment of theirs that prompted it, which the queue links to. The caller has
    asked `may_report_to_admins`, and found that reports on the person are not ignored."""
    prompted_by = {}
    if isinstance(about, Post):
        prompted_by = {'suspect_post_id': about.id, 'orig_post_title': about.title}
    elif about is not None:
        prompted_by = {'suspect_comment_id': about.id, 'orig_comment_body': about.body}
    return file_user_report(actor, person, reasons, words, title='Reported to the admins', status=REPORT_STATE_ESCALATED,
                            more={'to_admins': True, **prompted_by})
