"""Moderation through a member's C2S outbox and reads (C2S stage 31, docs/superpowers/specs/2026-12-28-c2s-moderation-design.md).

A moderator, a community's owner, or a holder of the site permission the website asks for, sends the activities this
server already takes from peers: a `Delete` with a reason (`summary`) of someone else's post or comment removes it and
its `Undo` restores it; `Lock` and its `Undo`; `Add` and `Remove` with a community's featured collection as `target`
(pin and unpin); `Block` of a person with a community as `target` (a ban) and its `Undo`; `Accept` of a held post
(approve); and on one of a community's reports, `Accept` (resolve), `Reject` (ignore) and `Flag` (escalate). Each act
goes through the shared function the website's button uses, which makes the website's permission check, records and
federates alike. app.activitypub.c2s dispatches here and logs what these functions return; the reads (`moderation` on
items and communities, a community's reports and bans, the review queue) are served by app.activitypub.routes.
"""
import re
from datetime import date, datetime

from flask import g
from sqlalchemy import select, true

from app.rfc3339 import utc_z
from app.activitypub.c2s_reading import _PG_INT_MAX, known_actor
from app.activitypub.c2s_refusal import Refused
from app.activitypub.util import find_liked_object
from app.constants import POST_STATUS_REVIEWING, REPORT_STATE_NEW, SRC_API
from app.extensions import db
from app.local_only import hidden_here, without_local_only_actors
from app.models import Community, CommunityBan, Post, PostReply, Report, User
from app.permissions import domain_clause, domains_for, user_access
from app.shared import community_bans, post_review
from app.shared import post as shared_post
from app.shared import reply as shared_reply
from app.shared.report import (escalate_report, escalation_reason, escalation_refusal, ignore_report, moderator_refusal,
                               resolve_report)
from app.utils import Authorised, can_moderate, can_moderate_at_all, html_to_text
from app.visibility import visible_to_clause

NOT_A_MODERATOR = 'You are not a moderator of this community'
REASON_MAX = 255
NOTE_MAX = 255
_REPORT_KINDS = {0: 'person', 1: 'post', 2: 'comment', 3: 'community', 4: 'conversation'}


def _unknown() -> Refused:
    """The refusal for something named that is not found here or not the owner's to moderate: one answer for both."""
    return Refused('unknown object')


def plain(value) -> str:
    """A text property as plain text on one line, or '' when it is not text."""
    return ' '.join(html_to_text(value).split()) if isinstance(value, str) else ''


def _grants(community: Community, owner: User) -> dict:
    """What the owner may do in `community`, asked once a request: a moderator (owners included) may all of it; a
    holder of a site permission split out of 'moderate all communities' may what it covers. Kept in `g`, as a read asks
    for every item it lists."""
    cache = g.setdefault('c2s_moderation_grants', {})
    key = (community.id, owner.id)
    if key not in cache:
        cache[key] = {'all': can_moderate(community, owner),
                      'remove': can_moderate(community, owner, 'remove and restore content'),
                      'lock': can_moderate(community, owner, 'turn comments off')}
    return cache[key]


def acts(obj, owner: User) -> list[str]:
    """M1: the moderation acts the owner may take on post or comment `obj`, each from the check the website's button
    makes: `remove` (not their own), `lock` or `unlock`, for a post `pin` or `unpin`, `ban` of its author (not their
    own, not a moderator of the community, not already banned), and `approve` of a held post. Empty for a member who
    may do none of it."""
    community = obj.community
    grants = _grants(community, owner)
    found = []
    if grants['remove'] and obj.user_id != owner.id:
        found.append('remove')
    if grants['lock']:
        locked = not obj.comments_enabled if isinstance(obj, Post) else obj.replies_enabled is False
        found.append('unlock' if locked else 'lock')
    if isinstance(obj, Post) and grants['all']:
        found.append('unpin' if obj.sticky else 'pin')
    if grants['all'] and obj.user_id != owner.id and not community.is_moderator(obj.author) and \
            not community_bans.is_banned(community, obj.author):
        found.append('ban')
    if isinstance(obj, Post) and post_review.is_held(obj) and post_review.may_approve(obj, owner):
        found.append('approve')
    return found


def may_work_reports(community: Community, owner: User) -> bool:
    """Whether the owner may work `community`'s reports: a moderator, or a holder of 'administer all communities', as
    the website's queue asks."""
    return community.is_moderator(owner) or user_access('administer all communities', owner.id, on=community)


def may_ban(community: Community, owner: User) -> bool:
    """Whether the owner may ban people from `community` at all (who they may not ban is asked per person)."""
    return community.is_moderator(owner) or user_access('moderate all communities', owner.id, on=community)


def reports_url(owner: User, community: Community) -> str:
    """The owner's read of `community`'s open reports."""
    return f'{owner.public_url()}/communities/{community.id}/reports'


def bans_url(owner: User, community: Community) -> str:
    """The owner's read of the people banned from `community`."""
    return f'{owner.public_url()}/communities/{community.id}/bans'


def report_url(owner: User, report: Report) -> str:
    """One report as the owner's queue names it, which an Accept, Reject or Flag names as its object."""
    return f'{owner.public_url()}/reports/{report.id}'


def community_moderation(community: Community, owner: User) -> dict:
    """M1: what a community item adds for an owner who moderates it: `reports` and `bans`, the addresses of its open
    reports and its banned people, each when they may work it; empty otherwise."""
    found = {}
    if may_work_reports(community, owner):
        found['reports'] = reports_url(owner, community)
    if may_ban(community, owner):
        found['bans'] = bans_url(owner, community)
    return found


def _target(url, owner: User):
    """The post or comment `url` names for a moderation act: known here, not hidden on this storefront, and in a
    community where the owner may take some act, as the website's refuse_invisible_unless_moderating admits; a moderator
    may act on what they could not otherwise open. None otherwise."""
    row = find_liked_object(url) if isinstance(url, str) else None
    if row is None or hidden_here(row, True) or not can_moderate_at_all(row.community, owner):
        return None
    return row


def remove(url, summary, owner: User, auth: Authorised) -> str | None:
    """M2: someone else's post or comment removed with the reason in `summary`, returning the address removed; None
    when `url` names nothing the owner moderates or something of their own, which the outbox deletes as before."""
    row = _target(url, owner)
    if row is None or row.user_id == owner.id or row.deleted:
        return None
    if not _grants(row.community, owner)['remove']:
        raise Refused(NOT_A_MODERATOR, 403)
    reason = plain(summary)
    if not reason:
        raise Refused('Give the reason in summary')
    reason = reason[:REASON_MAX]
    if isinstance(row, Post):
        shared_post.mod_remove_post(row.id, reason, SRC_API, auth)
    else:
        shared_reply.mod_remove_reply(row.id, reason, SRC_API, auth)
    return row.ap_id


def restore(undone: dict, owner: User, auth: Authorised) -> str:
    """M2: the Undo of a removal: the post or comment restored, returning its address. Refused for something of the
    owner's own or deleted by its author (the outbox never undoes a member's own delete), and for one not removed."""
    row = _target(_url_of(undone.get('object')), owner)
    if row is None or row.user_id == owner.id or not row.deleted or not _removed_by_moderator(row):
        raise _unknown()
    if not _grants(row.community, owner)['remove']:
        raise Refused(NOT_A_MODERATOR, 403)
    reason = plain(undone.get('summary'))[:REASON_MAX]
    if isinstance(row, Post):
        shared_post.mod_restore_post(row.id, reason, SRC_API, auth)
    else:
        shared_reply.mod_restore_reply(row.id, reason, SRC_API, auth)
    return row.ap_id


def _removed_by_moderator(row) -> bool:
    """Whether `row` was deleted by a moderator's removal: `deleted_by` names someone other than its author, or is -1,
    a moderator's removal of their own comment. Never its author's own delete, nor content hidden for another reason
    under a negative marker (such as a Bluesky account gone inactive), which a restore must not bring back."""
    return row.deleted_by == -1 or (row.deleted_by is not None and row.deleted_by > 0 and
                                    row.deleted_by != row.user_id)


def lock(url, locked: bool, owner: User, auth: Authorised) -> str:
    """M3: a post's thread, or one comment's answers, locked (`locked`) or unlocked, returning its address."""
    row = _target(url, owner)
    if row is None or row.deleted:
        raise _unknown()
    if not _grants(row.community, owner)['lock']:
        raise Refused(NOT_A_MODERATOR, 403)
    if isinstance(row, Post):
        shared_post.lock_post(row.id, locked, SRC_API, auth)
    else:
        shared_reply.lock_post_reply(row.id, locked, SRC_API, auth)
    return row.ap_id


def featured_urls(community: Community) -> set[str]:
    """The addresses a community's featured collection goes by: the one this server serves, the one stored from its
    actor, and the one built from its profile id."""
    found = {f'{community.public_url()}/featured'}
    if community.ap_featured_url:
        found.add(community.ap_featured_url)
    if community.ap_profile_id:
        found.add(f'{community.ap_profile_id}/featured')
    return found


def pin(url, target, featured: bool, owner: User, auth: Authorised) -> str | None:
    """M4: the post `url` names pinned to its community (`featured`) or unpinned, when `target` is that community's
    featured collection, returning the post's address; None when `target` is not, which the outbox handles as before.
    """
    row = find_liked_object(url) if isinstance(url, str) else None
    if not isinstance(row, Post) or not isinstance(target, str) or target not in featured_urls(row.community):
        return None
    row = _target(url, owner)
    if row is None or row.deleted:
        raise _unknown()
    if not _grants(row.community, owner)['all']:
        raise Refused(NOT_A_MODERATOR, 403)
    shared_post.sticky_post(row.id, featured, SRC_API, auth)
    return row.ap_id


def _banned_community(target, owner: User) -> Community:
    """The community a ban names as `target`, where the owner may ban people."""
    community = known_actor(target) if isinstance(target, str) else None
    if not isinstance(community, Community) or community.banned:
        raise _unknown()
    if not may_ban(community, owner):
        raise Refused(NOT_A_MODERATOR, 403)
    return community


def _banned_person(url, community: Community) -> User:
    """The person a ban names, not one of the community's moderators."""
    person = known_actor(url) if isinstance(url, str) else None
    if not isinstance(person, User) or person.deleted:
        raise _unknown()
    if community.is_moderator(person):
        raise Refused('A moderator of this community cannot be banned from it', 403)
    return person


def _end(value) -> date | None:
    """A ban's `endTime` as a date: an ISO date or date-time, or absent; anything else is refused."""
    if value is None:
        return None
    if isinstance(value, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    elif isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace('Z', '+00:00')).date()
        except ValueError:
            pass
    raise Refused('endTime is not a date')


def _flag_value(activity: dict, name: str) -> bool:
    """A boolean of the ban (`removePosts`, `removeComments`): absent is false, anything not a boolean is refused."""
    value = activity.get(name, False)
    if not isinstance(value, bool):
        raise Refused(f'{name} is not true or false')
    return value


def removes_content(activity: dict) -> bool:
    """Whether a ban asks for the person's posts or comments to be removed too, which takes the scope a removal takes.
    """
    return activity.get('removePosts') is True or activity.get('removeComments') is True


def names_community(activity: dict) -> bool:
    """Whether a Block names a `target`, which makes it a ban from a community rather than the owner's own block."""
    return activity.get('target') is not None


def ban(activity: dict, owner: User) -> dict:
    """M5: the person the Block's object names banned from the community its `target` names, with `summary` the reason
    (required), `endTime` an optional end, and `removePosts` and `removeComments` the website's two ticks. Returns what
    the logged Block names."""
    community = _banned_community(_url_of(activity.get('target')), owner)
    person = _banned_person(_url_of(activity.get('object')), community)
    reason = plain(activity.get('summary'))
    if not reason:
        raise Refused('Reason is required.')
    end = _end(activity.get('endTime'))
    remove_posts, remove_comments = _flag_value(activity, 'removePosts'), _flag_value(activity, 'removeComments')
    community_bans.ban_from_community(community, person, owner, reason[:REASON_MAX], end, remove_posts,
                                      remove_comments)
    named = {'object': person.public_url(), 'target': community.public_url(), 'summary': reason[:REASON_MAX]}
    if end is not None:
        named['endTime'] = end.isoformat()
    return named


def unban(undone: dict, owner: User) -> dict:
    """M5: the Undo of a ban: the person's ban from the community lifted (one not banned changes nothing). Returns what
    the logged Undo's object names."""
    community = _banned_community(_url_of(undone.get('target')), owner)
    person = _banned_person(_url_of(undone.get('object')), community)
    if community_bans.is_banned(community, person):
        community_bans.unban_from_community(community, person, owner)
    return {'object': person.public_url(), 'target': community.public_url()}


def _url_of(value) -> str | None:
    """The URL a property names: the string itself, or a linked object's `id`."""
    if isinstance(value, dict):
        value = value.get('id')
    return value if isinstance(value, str) else None


def held_post(url, owner: User) -> Post | None:
    """The held post `url` names, when the owner may approve it (M6); None for anything else, which the outbox's Accept
    handles as before. A held post the owner may not approve is not told apart from one unknown."""
    row = find_liked_object(url) if isinstance(url, str) else None
    if not isinstance(row, Post) or not post_review.is_held(row) or hidden_here(row, True) or \
            not post_review.may_approve(row, owner):
        return None
    return row


def approve(post: Post) -> str:
    """M6: held `post` published, as the website's approve button does; returns its address."""
    post_review.approve_post(post)
    return post.ap_id


def names_report(url, owner: User) -> bool:
    """Whether `url` is in the form of one of the owner's report addresses."""
    return isinstance(url, str) and re.fullmatch(re.escape(f'{owner.public_url()}/reports/') + r'[0-9]{1,10}', url) \
        is not None


def _report(url: str, owner: User) -> tuple[Report, Community]:
    """The open report `url` names, in a community whose reports the owner may work; refused alike when unknown,
    closed, or another community's."""
    key = int(url.rsplit('/', 1)[1])
    report = db.session.get(Report, key) if key <= _PG_INT_MAX else None
    community = db.session.get(Community, report.in_community_id) \
        if report is not None and report.in_community_id is not None else None
    if community is None or report.status != REPORT_STATE_NEW or report.deleted_at is not None or \
            not may_work_reports(community, owner):
        raise _unknown()
    return report, community


def resolve(activity: dict, owner: User) -> str:
    """M7: an `Accept` of a report resolves it, with `content` the note and `alsoResolveOthers` the website's tick."""
    report, community = _report(activity['object'], owner)
    if (refusal := moderator_refusal(owner, report, community)) is not None:
        raise Refused(refusal, 403)
    note = plain(activity.get('content'))
    if len(note) > NOTE_MAX:
        raise Refused(f'The note is over {NOTE_MAX} characters')
    resolve_report(report, _flag_value(activity, 'alsoResolveOthers'), owner, note)
    return activity['object']


def ignore(activity: dict, owner: User) -> str:
    """M7: a `Reject` of a report ignores it, and the suspect's future reports, as the website's Ignore does."""
    report, community = _report(activity['object'], owner)
    if (refusal := moderator_refusal(owner, report, community)) is not None:
        raise Refused(refusal, 403)
    ignore_report(report, owner)
    return activity['object']


def escalate(activity: dict, owner: User) -> str:
    """M7: a `Flag` of a report passes it to the admins, with `content` the reason (required), after the reporter's
    description, as the website's Escalate keeps it; never a report about the owner themselves."""
    report, _community = _report(activity['object'], owner)
    if (refusal := escalation_refusal(owner, report)) is not None:
        raise Refused(refusal, 403)
    reason = plain(activity.get('content'))
    if not reason:
        raise Refused('Give the reason for the admins in content')
    escalate_report(report, owner, escalation_reason(report, reason[:REASON_MAX]))
    return activity['object']


def report_item(report: Report, owner: User) -> dict:
    """One open report as the community's reports read lists it: a Flag with its own address, the reported post,
    comment or person's address as `object` (none for a conversation), its reasons and description as `summary` and
    `content`, its kind and when it was made. The reporter is not named, as the website's queue does not."""
    item = {'type': 'Flag', 'id': report_url(owner, report), 'summary': report.reasons or '',
            'content': report.description or '', 'reportKind': _REPORT_KINDS.get(report.type, 'person'),
            'published': utc_z(report.created_at, 'seconds')}
    if report.suspect_post_reply_id and (reply := db.session.get(PostReply, report.suspect_post_reply_id)):
        item['object'] = reply.ap_id
        item['inReplyTo'] = reply.post.ap_id
    elif report.suspect_post_id and (post := db.session.get(Post, report.suspect_post_id)):
        item['object'] = post.ap_id
    elif report.suspect_user_id and (person := db.session.get(User, report.suspect_user_id)):
        item['object'] = person.public_url()
    return item


def open_reports(community: Community):
    """The query for `community`'s open reports, newest first, as the website's queue lists them."""
    return Report.query.filter(Report.in_community_id == community.id, Report.status == REPORT_STATE_NEW,
                               Report.deleted_at.is_(None)).order_by(Report.id.desc())


def ban_items(community: Community) -> list[dict]:
    """The people banned from `community`, as the website's subscribers page lists them (local-only actors left out),
    each a Block with the person, the reason and the end."""
    rows = without_local_only_actors(
        db.session.query(User, CommunityBan).join(CommunityBan, CommunityBan.user_id == User.id)
        .filter(CommunityBan.community_id == community.id), User).order_by(CommunityBan.created_at.desc()).all()
    items = []
    for person, row in rows:
        item = {'type': 'Block', 'object': {'type': 'Person', 'id': person.public_url(),
                                            'preferredUsername': person.user_name, 'name': person.display_name()},
                'target': community.public_url(), 'summary': row.reason or ''}
        if row.ban_until is not None:
            item['endTime'] = row.ban_until.date().isoformat()
        items.append(item)
    return items


def review_domains(owner: User) -> frozenset[int] | None | bool:
    """The domains whose held posts the owner may approve: None for every one, a set for some, False for none, which
    the review read refuses."""
    domains = domains_for('moderate all communities', owner.id)
    return False if domains == frozenset() else domains


def held_posts(domains: frozenset[int] | None):
    """The query for the held posts in `domains` (None for all), oldest first, as the website's approval list shows
    them."""
    return Post.query.filter(Post.deleted.is_(False), Post.status == POST_STATUS_REVIEWING,
                             visible_to_clause(Post, None),
                             true() if domains is None else
                             Post.community_id.in_(select(Community.id).where(domain_clause(Community.site_domain_id,
                                                                                            domains)))) \
        .order_by(Post.posted_at, Post.id)
