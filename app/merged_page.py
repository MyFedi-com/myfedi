"""What a merged community page shows beside its posts, for both UIs: `/c/<name>` when it shows several same-named
communities to a reader without instance details (docs/superpowers/specs/2026-12-30-merged-community-page-design.md).

`merged_page` builds it once from the page's members, and nothing here looks for other communities:
`plain_names.merged_view_members` has already left out what the reader may not see, so no moderator, rule or count can
tell them of one. Counts are of distinct people, and leave out the posts and comments a reader like this one is never
shown. Another server's totals cannot be checked for overlap, so they are never used.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from flask import current_app
from flask_login import current_user
from sqlalchemy import func, or_, text

from app.community_rules import local_rules
from app.constants import POST_STATUS_REVIEWING
from app.extensions import cache, db
from app.local_only import unlisted_sql, without_local_only_actors
from app.models import Community, CommunityMember, Post, PostReply, User, utcnow
from app.plain_names import host_of
from app.rules_text import without_rules
from app.utils import etag_stamp, user_access
from app.visibility import listable_sql

COUNTS_KEPT_SECONDS = 3600
OPEN_GROUPS = 3   # moderator groups shown before "Show more"
_AWAY = timedelta(days=60)   # a moderator unseen this long is inactive, as on a single community's page


@dataclass(frozen=True)
class Moderator:
    """A moderator in the first group they belong to, with the hosts of the page's other communities they moderate."""
    user: User
    also_on: tuple[str, ...]


@dataclass(frozen=True)
class ModeratorGroup:
    """One community's moderators. `kept_private`: its list is private, so nobody is named. `listed_above`: every one of
    them is in an earlier group. `wanted`: it asks for more moderators. `inactive` is only ever true for a reader who can
    do something about it."""
    community: Community
    host: str
    moderators: tuple[Moderator, ...]
    kept_private: bool
    listed_above: bool
    wanted: bool
    inactive: bool


@dataclass(frozen=True)
class MergedPage:
    """The merged page of `members`. `elsewhere` are those whose rules a link leads to; `description_host` names the
    server the description is from, None when it is ours. `retention` is the days posts are kept when every member keeps
    them as long, else None. `stamp` changes when anything here does, for the page's ETag."""
    members: tuple[Community, ...]
    hosts: dict[int, str]
    rules: str | None
    elsewhere: tuple[Community, ...]
    description: str
    description_host: str | None
    groups: tuple[ModeratorGroup, ...]
    people: int
    active_weekly: int
    active_monthly: int
    posts: int
    comments: int
    retention: int | None
    stamp: str


def merged_page(members: list[Community]) -> MergedPage:
    """What the page of `members` (the page's own community first) shows this request's reader."""
    local = next((member for member in members if member.ap_id is None), None)
    hosts = {member.id: host_of(member) for member in members}
    rules = local_rules(local) if local is not None else None
    first = members[0]
    description = first.description_html or ''
    if first is local and rules is not None and not (local.rules or '').strip():
        description = without_rules(description)
    groups = _moderator_groups(sorted(members, key=lambda member: member is not local), hosts)
    counts = _counts(tuple(sorted(hosts)), *_shown_sql())
    kept_for = {member.content_retention for member in members}
    retention = kept_for.pop() if len(kept_for) == 1 else None
    shown = [counts, rules, description, sorted(member.content_retention or 0 for member in members), [(group.community.id, [moderator.user.id for moderator in group.moderators],
                                           group.kept_private, group.wanted) for group in groups]]
    return MergedPage(members=tuple(members), hosts=hosts, rules=rules,
                      elsewhere=tuple(member for member in members if member is not local), description=description,
                      description_host=None if first is local else hosts[first.id], groups=groups,
                      retention=retention if retention != -1 else None, stamp=etag_stamp(shown), **counts)


def _moderator_groups(members: list[Community], hosts: dict[int, str]) -> tuple[ModeratorGroup, ...]:
    """The members with moderators to show, or something to say about them, in the order given. One query, whatever
    their number."""
    rows = without_local_only_actors(
        db.session.query(CommunityMember.community_id, User).join(User, User.id == CommunityMember.user_id).filter(
            CommunityMember.community_id.in_(hosts), User.deleted.is_(False),
            or_(CommunityMember.is_owner.is_(True), CommunityMember.is_moderator.is_(True))), User)
    of_community: dict[int, list[User]] = {member.id: [] for member in members}
    for community_id, user in rows.order_by(CommunityMember.is_owner.desc().nulls_last(), User.id):
        of_community[community_id].append(user)
    public = [member for member in members if not member.private_mods]
    groups, listed = [], set()
    for member in members:
        users = of_community[member.id]
        wanted = bool(member.new_mods_wanted or (member.is_local() and member.un_moderated))
        if member.private_mods:
            groups.append(ModeratorGroup(member, hosts[member.id], (), True, False, wanted, _all_away(member, users)))
            continue
        if not users and not wanted:
            continue
        new = [user for user in users if user.id not in listed]
        listed.update(user.id for user in new)
        groups.append(ModeratorGroup(
            member, hosts[member.id],
            tuple(Moderator(user, tuple(hosts[other.id] for other in public if other is not member
                                        and any(user is peer for peer in of_community[other.id]))) for user in new),
            False, bool(users) and not new, wanted, _all_away(member, users)))
    return tuple(groups)


def _all_away(community: Community, moderators: list[User]) -> bool:
    """Whether to tell the reader that none of `community`'s moderators has been seen lately: staff who can moderate it
    are told, as on its own page."""
    since = utcnow() - _AWAY
    return bool(moderators) and current_user.is_authenticated and all(user.last_seen < since for user in moderators) \
        and user_access('moderate all communities', current_user.id, on=community)


def _shown_sql() -> tuple[str, str]:
    """The conditions that this request's reader may be shown the post aliased p, and the comment aliased pr on it: the
    ones community_post_query lists by, without what is one person's choice (their blocks, filters and hidden marks)."""
    post = f"{listable_sql('p')} AND NOT {unlisted_sql('p', Post)}"
    comment = f"{listable_sql('pr')} AND NOT {unlisted_sql('pr', PostReply)}"
    if not current_user.is_authenticated:
        post += ' AND p.nsfl IS NOT TRUE'
        if not current_app.config['CONTENT_WARNING']:
            post += ' AND p.nsfw IS NOT TRUE'
            comment += ' AND pr.nsfw IS NOT TRUE'
    return post, comment


@cache.memoize(timeout=COUNTS_KEPT_SECONDS)
def _counts(community_ids: tuple[int, ...], post_shown: str, comment_shown: str) -> dict[str, int]:
    """The page's figures, by the name MergedPage has for each. The key is the ids and the conditions of `_shown_sql`
    themselves, so readers who are shown different things have figures of their own."""
    ids = list(community_ids)
    people = db.session.query(func.count(CommunityMember.user_id.distinct())).join(
        User, User.id == CommunityMember.user_id).filter(
        CommunityMember.community_id.in_(ids), CommunityMember.is_banned.is_(False), User.ap_id.is_(None),
        User.bot.is_(False), User.banned.is_(False)).scalar()
    now = utcnow()
    # The four kinds of activity calculate_community_activity_stats counts for one community
    active = db.session.execute(text(f'''
        SELECT count(DISTINCT user_id) FILTER (WHERE active_at > :week) AS weekly, count(DISTINCT user_id) AS monthly
        FROM (
            SELECT p.user_id, p.posted_at AS active_at FROM post p
            WHERE p.community_id = ANY(:ids) AND p.posted_at > :month AND p.from_bot IS FALSE AND {post_shown}
            UNION ALL
            SELECT pr.user_id, pr.posted_at FROM post_reply pr JOIN post p ON p.id = pr.post_id
            WHERE pr.community_id = ANY(:ids) AND pr.posted_at > :month AND pr.from_bot IS FALSE
            AND {post_shown} AND {comment_shown}
            UNION ALL
            SELECT pv.user_id, pv.created_at FROM post_vote pv
            JOIN "user" u ON u.id = pv.user_id JOIN post p ON p.id = pv.post_id
            WHERE p.community_id = ANY(:ids) AND pv.created_at > :month AND u.bot IS FALSE AND {post_shown}
            UNION ALL
            SELECT prv.user_id, prv.created_at FROM post_reply_vote prv
            JOIN "user" u ON u.id = prv.user_id JOIN post_reply pr ON pr.id = prv.post_reply_id
            JOIN post p ON p.id = pr.post_id
            WHERE p.community_id = ANY(:ids) AND prv.created_at > :month AND u.bot IS FALSE
            AND {post_shown} AND {comment_shown}
        ) activity'''),  # noqa: S608 (_shown_sql's own text)
        {'ids': ids, 'week': now - timedelta(days=7), 'month': now - timedelta(weeks=4)}).one()
    # A cross-post counts once, as community_post_query lists it once
    posts = db.session.execute(text(f'''
        SELECT count(*) FROM post p
        WHERE p.community_id = ANY(:ids) AND p.deleted IS FALSE AND p.status > :reviewing AND {post_shown}
        AND NOT EXISTS (
            SELECT 1 FROM post copy WHERE copy.id = ANY(p.cross_posts) AND copy.id < p.id
            AND copy.community_id = ANY(:ids) AND copy.deleted IS FALSE AND copy.status > :reviewing)'''),  # noqa: S608
        {'ids': ids, 'reviewing': POST_STATUS_REVIEWING}).scalar()
    comments = db.session.execute(text(f'''
        SELECT count(*) FROM post_reply pr JOIN post p ON p.id = pr.post_id
        WHERE pr.community_id = ANY(:ids) AND pr.deleted IS FALSE AND p.deleted IS FALSE AND p.status > :reviewing
        AND {post_shown} AND {comment_shown}'''),  # noqa: S608
        {'ids': ids, 'reviewing': POST_STATUS_REVIEWING}).scalar()
    return {'people': people, 'active_weekly': active.weekly, 'active_monthly': active.monthly, 'posts': posts,
            'comments': comments}
