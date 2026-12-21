"""What resolving or ignoring a report does, for every queue that offers it.

The community moderation queue and the admin report queue both act on reports. The effects lived inline in the
community routes, so the admin queue could only show reports, never close them. They are here now, so the two queues
cannot drift apart, and both write the modlog entry neither wrote before. The APIs' report resolve (alpha's, which
Lemmy v3 and v4 call) acts through the same functions (`resolve_or_reopen`), with the queues' hierarchy
(`moderator_refusal`, `admin_refusal`).
"""
from sqlalchemy import text

from app.extensions import db
from app.constants import REPORT_STATE_DISCARDED, REPORT_STATE_NEW, REPORT_STATE_RESOLVED
from app.models import Community, Post, PostReply, Report, User, utcnow
from app.permissions import holds_any_grant, may_act_on_user, user_access
from app.utils import add_to_modlog


def _suspect(report: Report):
    """The comment, post or account whose `reports` counter the report raised, or None (a community or chat report)."""
    if report.suspect_post_reply_id:
        return db.session.get(PostReply, report.suspect_post_reply_id)
    if report.suspect_post_id:
        return db.session.get(Post, report.suspect_post_id)
    if report.suspect_user_id:
        return db.session.get(User, report.suspect_user_id)
    return None


def _mark_others(report: Report, status: int):
    """Every report about the same comment or post as `report` gets `status`. A report about an account, a community
    or a chat has no such siblings."""
    if report.suspect_post_reply_id:
        db.session.execute(text('UPDATE "report" SET status = :new_status '
                                'WHERE suspect_post_reply_id = :suspect_post_reply_id'),
                           {'new_status': status, 'suspect_post_reply_id': report.suspect_post_reply_id})
    elif report.suspect_post_id:
        db.session.execute(text('UPDATE "report" SET status = :new_status WHERE suspect_post_id = :suspect_post_id'),
                           {'new_status': status, 'suspect_post_id': report.suspect_post_id})


def _log(action: str, report: Report, actor: User, note: str):
    """The modlog entry for closing `report`: who did it, what the report was about, and their note. Resolving and
    ignoring were never logged, though the resolve form asked for a "Note for mod log" and threw it away."""
    add_to_modlog(action, actor=actor,
                  target_user=db.session.get(User, report.suspect_user_id) if report.suspect_user_id else None,
                  reason=note or '',
                  community=db.session.get(Community, report.in_community_id) if report.in_community_id else None,
                  post=db.session.get(Post, report.suspect_post_id) if report.suspect_post_id else None,
                  reply=db.session.get(PostReply, report.suspect_post_reply_id) if report.suspect_post_reply_id else None)


def resolve_report(report: Report, also_resolve_others: bool, actor: User, note: str = ''):
    """Close `report` as dealt with and reset the suspect's report counter; with `also_resolve_others`, close every
    other report about the same comment or post too. `actor` and `note` go to the modlog."""
    report.status = REPORT_STATE_RESOLVED
    report.updated = utcnow()   # when it was closed: the admin dashboard counts resolutions by it
    suspect = _suspect(report)
    if suspect is not None:
        suspect.reports = 0
    _log('resolve_report', report, actor, note)
    db.session.commit()
    # todo: remove unread notifications about this report
    if also_resolve_others:
        _mark_others(report, REPORT_STATE_RESOLVED)
        db.session.commit()


def ignore_report(report: Report, actor: User):
    """Discard `report` and every other report about the same comment or post, and set the suspect's counter to -1,
    which ignores its future reports. `actor` goes to the modlog.

    THIS report is marked first: the sweep only reaches reports that share a comment or post, so a report about an
    account used to stay in the queue as new forever."""
    report.status = REPORT_STATE_DISCARDED
    report.updated = utcnow()
    suspect = _suspect(report)
    if suspect is not None:
        suspect.reports = -1
    _log('ignore_report', report, actor, '')
    db.session.commit()
    _mark_others(report, REPORT_STATE_DISCARDED)
    db.session.commit()


def reopen_report(report: Report, actor: User) -> bool:
    """Put a closed (resolved or ignored) `report` back in the open queue, as new. Reopening an ignored report also
    lifts the ignore it put on its suspect (`reports` -1, which ignored their future reports). Its siblings stay as
    they are. False when it was open already."""
    if report.status not in (REPORT_STATE_RESOLVED, REPORT_STATE_DISCARDED):
        return False
    if report.status == REPORT_STATE_DISCARDED:
        suspect = _suspect(report)
        if suspect is not None and suspect.reports == -1:
            suspect.reports = 0
    report.status = REPORT_STATE_NEW
    report.updated = utcnow()
    _log('reopen_report', report, actor, '')
    db.session.commit()
    return True


def assign_report(report: Report, actor: User, assignee: User | None) -> None:
    """`assignee` takes `report` on (None: nobody has it). Only who is assigned changes."""
    new_id = assignee.id if assignee is not None else None
    if report.assigned_account_id == new_id:
        return
    report.assigned_account_id = new_id
    _log('assign_report' if new_id is not None else 'unassign_report', report, actor, '')
    db.session.commit()


def admin_refusal(actor: User, report: Report) -> str | None:
    """Why `actor` may not act on `report` from the admin queue (resolve, ignore, reopen, take on, delete), or None:
    never on a report about themselves, nor about an account they may not act on (app/permissions.py: RB6, only an
    admin on an admin). A report about no account (a community, a chat) is the scope's alone."""
    if report.suspect_user_id is None:
        return None
    if report.suspect_user_id == actor.id:
        return 'A report about yourself is for someone else to handle'
    suspect = db.session.get(User, report.suspect_user_id)
    if suspect is not None and not may_act_on_user(actor, suspect, 'administer all users'):
        return 'You may not act on the account this report is about'
    return None


SELF_REFUSAL = 'A report about yourself is for someone else to handle'
ABOVE_REFUSAL = 'You may not act on a report about someone above you'


def moderator_refusal(actor: User, report: Report, community: Community) -> str | None:
    """Why `actor` may not act on `report` from `community`'s moderation queue (resolve, ignore, reopen; the web's and
    the APIs'), or None. The caller has found them a moderator of it or a holder of a permission that reaches it.
    Never a report about themselves, nor about someone above them: an admin is above everyone but another admin
    (D1178); a holder of 'moderate all communities' or 'administer all communities' who may act on the suspect's
    account (RB6: instance-wide, or on its domain when it holds no grant) ranks above every community role; otherwise
    anyone holding a grant (site staff) is above them, and an owner of the community is above its other moderators. A report about no account is the queue's alone."""
    if report.suspect_user_id is None:
        return None
    if report.suspect_user_id == actor.id:
        return SELF_REFUSAL
    suspect = db.session.get(User, report.suspect_user_id)
    if suspect.is_admin():
        return None if actor.is_admin() else ABOVE_REFUSAL
    if any(may_act_on_user(actor, suspect, permission)
           for permission in ('moderate all communities', 'administer all communities')):
        return None   # site staff over this account (RB6) rank above every community role
    if holds_any_grant(suspect.id) or (community.is_owner(suspect) and not community.is_owner(actor)):
        return ABOVE_REFUSAL
    return None


def resolve_or_reopen(report: Report, resolved: bool, actor: User) -> None:
    """An API's report resolve (Lemmy's `resolved`), as the queues act: resolved, the queue's Resolve
    (`resolve_report`) of a report not resolved already, an ignored one included, as the community queue resolves any;
    not resolved, the queue's Reopen (`reopen_report`), which lifts an ignore and leaves an open report as it is. The
    caller has asked `moderator_refusal` or `admin_refusal`."""
    if not resolved:
        reopen_report(report, actor)
    elif report.status != REPORT_STATE_RESOLVED:
        resolve_report(report, also_resolve_others=False, actor=actor)


def may_delete(actor: User) -> bool:
    """Only an instance-wide 'administer all users' holder deletes a report, as only they see deleted ones."""
    return user_access('administer all users', actor.id)


def delete_report(report: Report, actor: User) -> None:
    """Take `report` out of every list and count (PeerTube's abuse delete), keeping it as evidence: it is marked deleted,
    by whom and when, and an instance-wide admin still finds it (the queue's Deleted filter). The caller asks
    `admin_refusal` and `may_delete`."""
    report.deleted_at = utcnow()
    report.deleted_by = actor.id
    _log('delete_report', report, actor, '')
    db.session.commit()
